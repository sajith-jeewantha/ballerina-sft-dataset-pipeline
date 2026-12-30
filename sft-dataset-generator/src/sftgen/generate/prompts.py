"""`generate-prompts`: fill each planned unit's open slots with written and reviewed prompts.

Per unit with open slots (see `sftgen.plan.planner` and docs/prompt_generation.md), in plan order:

1. **Ground** it (`sftgen.retrieval.grounding`): each item's own sources, Central symbols, FTS5
   neighbours (the budget is split between the items of a multi-item unit).
2. **Write**: one call to the prompt model (`QUESTION_GEN_MODEL`) with the items, the grounding and
   the slots (task type × difficulty). The template depends on the kind: `prompt_writer` (one item),
   `prompt_writer_multi` (items from one node, an edge or a topic, and how they connect) and
   `prompt_writer_codebase` (a project card from the codebase pool and its task). Prompts already
   accepted for the unit are shown, so gap-fill rounds don't repeat them.
3. **Filter**: too short, refers to "the excerpt", a near-duplicate of a prompt in the set, or
   overlapping the eval set (`balpipe_common.decontam`).
4. **Review**: one call to the teacher (`ANSWER_GEN_MODEL`, a different family) scores every
   remaining prompt (on_item, answerable, clear, realistic, task_fit, 1-5). Accepted = verdict
   accept and every score >= `prompts.min_score`.

Every prompt is saved with its status (`accepted` · `rejected` · `duplicate` · `eval_overlap`),
kind, unit, covers, context (the project pointer for codebase prompts), review and grounding.
LIMIT_GENERATING caps the prompts written per run (0 = no limit). A failed call leaves the unit's
slots open for the next run. At the end, `data/prompts/<set>/` gets `accepted.jsonl`,
`rejected.jsonl`, `coverage.json` and `manifest.json`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from balpipe_common.config import ConfigError, PromptsCfg, Settings
from balpipe_common.db import Database, RunTracker
from balpipe_common.decontam import Decontaminator
from balpipe_common.ids import content_hash

from sftgen.clean.dedup import QuestionDeduper
from sftgen.generate.llm import LLMClient, Usage, load_prompt
from sftgen.generate.questions import record_usage
from sftgen.plan.planner import Unit, plan, plan_with_pool, summary
from sftgen.retrieval import fts, symbols
from sftgen.retrieval.grounding import Grounding, ground_item

log = logging.getLogger(__name__)

WRITE, REVIEW = "write-prompts", "review-prompts"
SCORES = ("on_item", "answerable", "clear", "realistic", "task_fit")
CONTEXT_REF_RE = re.compile(r"\b(the|this|above|these) (excerpts?|reference|passages?|documentation above|"
                            r"knowledge items?|slot|metadata|project card)\b", re.I)
WRITERS = {"single": "prompt_writer", "codebase": "prompt_writer_codebase"}  # every other kind: prompt_writer_multi
KIND_NOTES = {
    "same_node": "They are parts of the same topic ({title}); one realistic task uses them together.",
    "linked": "{source} uses {target}{via}: a realistic task where both meet.",
    "prerequisite": "{source} builds on {target}: a task where the prerequisite matters for the main item.",
    "comparison": "{source} and {target} are alternatives or related choices: a request where choosing or "
                  "combining them matters.",
    "scenario": "A realistic application scenario for {title} that needs the other items too.",
}
TASK_NOTES = {
    "extend": "Ask to add or change something in this project that needs the knowledge items.",
    "add_feature": "The project does not use the first knowledge item yet. Ask to add a feature to the project "
                   "that needs it.",
    "upgrade": "The project was last built with Ballerina {version}. Ask to move it to the current Swan Lake "
               "release and fix what breaks or is deprecated, and, in the same change, to add or rework the part "
               "that needs the knowledge items.",
    "explain": "Ask how this project does something it plausibly does (going by its description and imports), or "
               "whether it does it correctly, so that answering needs the knowledge items.",
    "add_tests": "The project has no tests. Ask for tests for a part of it; the tests need the knowledge items.",
}


class Written(BaseModel):
    slot: int
    prompt: str


class WrittenList(BaseModel):
    prompts: list[Written] = Field(default_factory=list)


class Review(BaseModel):
    slot: int
    on_item: int = 0
    answerable: int = 0
    clear: int = 0
    realistic: int = 0
    task_fit: int = 0
    verdict: str = "reject"
    reason: str = ""


class ReviewList(BaseModel):
    reviews: list[Review] = Field(default_factory=list)


def family(model: str) -> str:
    """'deepseek/deepseek-v4.1-flash' -> 'deepseek'; 'qwen/qwen3.8-flash' -> 'qwen'."""
    return model.split("/", 1)[0].lower() if "/" in model else re.split(r"[-_.:]", model.lower())[0]


def check_models(s: Settings) -> tuple[str, str]:
    writer, reviewer = s.writer_model, s.prompt_reviewer_model
    if not writer or not reviewer:
        raise ConfigError("set QUESTION_GEN_MODEL (writes prompts) and ANSWER_GEN_MODEL (reviews them) in .env")
    if family(writer) == family(reviewer):
        raise ConfigError(f"the reviewer ({reviewer}) must be a different model family from the writer ({writer})")
    return writer, reviewer


def accept(r: Review, min_score: int) -> bool:
    return r.verdict.strip().lower() == "accept" and all(getattr(r, k) >= min_score for k in SCORES)


@dataclass
class Outcome:
    plan: Unit
    grounding: Grounding
    round: int
    rows: list[dict[str, Any]]
    error: str | None = None


def _slots_text(slots: list[tuple[str, str]]) -> str:
    return "\n".join(f"{i}. {task} · {diff}" for i, (task, diff) in enumerate(slots, 1))


def _existing_text(prompts: list[str]) -> str:
    if not prompts:
        return ""
    shown = "\n".join(f"- {p[:300]}" for p in prompts[:12])
    return f"\nRequests already written for this item (write different ones):\n{shown}\n"


def _items_text(u: Unit) -> str:
    return "\n".join(f"- [{i['ref']}] ({u.nodes[i['node_id']]['title']}) {i['text']}" for i in u.items)


def kind_note(u: Unit) -> str:
    if u.kind in ("single", "codebase"):
        return ""
    title = lambda nid: f"{u.nodes[nid]['title'] if nid in u.nodes else nid} (`{nid}`)"  # noqa: E731
    e = u.edge or {}
    via = f" through {', '.join(e.get('via') or [])}" if e.get("via") else ""
    return KIND_NOTES[u.kind].format(title=title(u.item["node_id"]), source=title(e.get("source", "")),
                                     target=title(e.get("target", "")), via=via)


def task_note(u: Unit) -> str:
    version = (u.entry.data.get("ballerina_version") if u.entry else None) or "an older Swan Lake update"
    return TASK_NOTES.get(u.task or "", "").format(version=version)


def ground_unit(db: Database, u: Unit, cfg: PromptsCfg) -> Grounding:
    """One item: its grounding. Several: each item's grounding with the budget split, merged."""
    if len(u.items) == 1:
        return ground_item(db, u.item, u.node, cfg)
    share = cfg.model_copy(update={"max_grounding_tokens": max(600, cfg.max_grounding_tokens // len(u.items))})
    g = Grounding()
    seen: set[tuple[str, str]] = set()
    for it in u.items:
        part = ground_item(db, it, u.nodes[it["node_id"]], share)
        for ex in part.excerpts:
            if (ex.url, ex.text) not in seen:
                seen.add((ex.url, ex.text))
                g.excerpts.append(ex)
        for attr in ("chunk_ids", "repo_file_ids", "symbols"):
            cur = getattr(g, attr)
            cur.extend(x for x in getattr(part, attr) if x not in cur)
    return g


class PromptGenerator:
    def __init__(self, s: Settings, db: Database, run: RunTracker, client: LLMClient) -> None:
        self.s = s
        self.cfg = s.prompts
        self.db = db
        self.run = run
        self.client = client
        self.writer, self.reviewer = check_models(s)
        self.w_prompts = {k: load_prompt(v) for k, v in (*WRITERS.items(), ("multi", "prompt_writer_multi"))}
        self.r_prompt = load_prompt("prompt_reviewer")
        self.dedup = QuestionDeduper(self.cfg.near_duplicate_threshold)
        for r in db.query("SELECT prompt FROM prompts WHERE set_name = ? AND status IN ('accepted', 'rejected')",
                          (self.cfg.set_name,)):
            self.dedup.add(r["prompt"])
        self.decontam = Decontaminator.from_db(db, s.eval_)

    async def item(self, p: Unit, slots: list[tuple[str, str]]) -> Outcome:
        g = ground_unit(self.db, p, self.cfg)
        rnd = p.rounds + 1
        existing = [r["prompt"] for r in self.db.query(
            "SELECT prompt FROM prompts WHERE set_name = ? AND COALESCE(unit_id, 'item:' || ref) = ? "
            "AND status = 'accepted' ORDER BY id", (self.cfg.set_name, p.id))]
        card = p.entry.card(self.cfg.codebase.max_card_imports) if p.entry else ""
        note = kind_note(p)
        common = {"ref": p.ref, "node_title": p.node["title"], "item_text": p.item["text"],
                  "items": _items_text(p), "grounding": g.render(),
                  "kind_note": f"\nHow they connect: {note}\n" if note else "",
                  "project": f"\nThe request is about this project (the assistant will read its code):\n"
                             f"{card}\nTask: {p.task}\n" if card else ""}
        modules = sorted({m for n in p.nodes.values() for m in n["modules"]})
        out_of_scope = [x for n in p.nodes.values() for x in n["out_of_scope"]]
        w_prompt = self.w_prompts.get(p.kind, self.w_prompts["multi"])
        try:
            written, usage = await self.client.chat_json(
                self.writer, w_prompt, WrittenList, temperature=self.cfg.writer_temperature,
                max_tokens=self.cfg.max_writer_tokens, node_summary=p.node["summary"],
                modules=", ".join(modules) or "(language features)",
                out_of_scope="; ".join(out_of_scope) or "none", existing=_existing_text(existing),
                slots=_slots_text(slots), **{**common, "kind_note": note, "project": card, "task": p.task or "",
                                             "task_note": task_note(p)})
            record_usage(self.db, self.run, WRITE, usage, self.writer, True)
        except Exception as exc:
            record_usage(self.db, self.run, WRITE, None, self.writer, False)
            return Outcome(p, g, rnd, [], f"writer: {type(exc).__name__}: {exc}"[:500])

        rows: list[dict[str, Any]] = []
        to_review: list[dict[str, Any]] = []
        for w in written.prompts:
            if not 1 <= w.slot <= len(slots):
                continue
            task, diff = slots[w.slot - 1]
            text = w.prompt.strip()
            row = {"slot": w.slot, "task_type": task, "difficulty": diff, "prompt": text, "status": "",
                   "review": None, "eval_overlap": None}
            if len(text) < 20 or CONTEXT_REF_RE.search(text):
                row.update(status="rejected", review={"filter": "too short or refers to its sources"})
            elif self.dedup.is_duplicate(text) or self.db.scalar("SELECT 1 FROM prompts WHERE prompt_hash = ?",
                                                                 (content_hash(text.lower()),)):
                row.update(status="duplicate")
            elif (hit := self.decontam.check(text)) is not None:
                row.update(status="eval_overlap", eval_overlap=hit)
            else:
                to_review.append(row)
                self.dedup.add(text)
            rows.append(row)

        if to_review:
            candidates = "\n\n".join(f"--- slot {r['slot']} · {r['task_type']} · {r['difficulty']}\n{r['prompt']}"
                                     for r in to_review)
            try:
                reviews, usage = await self.client.chat_json(
                    self.reviewer, self.r_prompt, ReviewList, temperature=self.cfg.reviewer_temperature,
                    max_tokens=self.cfg.max_reviewer_tokens, candidates=candidates,
                    task_types=", ".join(self.cfg.task_mix), **common)
                record_usage(self.db, self.run, REVIEW, usage, self.reviewer, True)
            except Exception as exc:
                record_usage(self.db, self.run, REVIEW, None, self.reviewer, False)
                # not saved: the slots stay open and the writer's response is cached for the retry
                return Outcome(p, g, rnd, [], f"reviewer: {type(exc).__name__}: {exc}"[:500])
            by_slot = {r.slot: r for r in reviews.reviews}
            for row in to_review:
                rv = by_slot.get(row["slot"])
                if rv is None:
                    row.update(status="rejected", review={"filter": "no review returned"})
                    continue
                row.update(status="accepted" if accept(rv, self.cfg.min_score) else "rejected",
                           review=rv.model_dump(exclude={"slot"}))
        return Outcome(p, g, rnd, rows)

    def save(self, out: Outcome) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in out.rows:
            h = content_hash(row["prompt"].lower())
            if self.db.scalar("SELECT 1 FROM prompts WHERE prompt_hash = ?", (h,)):
                h = content_hash(f"{row['prompt'].lower()}\x1f{out.plan.id}\x1f{out.round}\x1f{row['slot']}")
                if self.db.scalar("SELECT 1 FROM prompts WHERE prompt_hash = ?", (h,)):
                    continue
            u = out.plan
            context = u.context() or ({"edge": u.edge} if u.edge else None)
            self.db.insert("prompts", {
                "set_name": self.cfg.set_name, "ref": u.ref, "node_id": u.item["node_id"],
                "task_type": row["task_type"], "difficulty": row["difficulty"], "prompt": row["prompt"],
                "prompt_hash": h, "covers": json.dumps(u.covers), "kind": u.kind, "unit_id": u.id,
                "context_mode": u.context_mode, "context": json.dumps(context) if context else None,
                "grounding": json.dumps(out.grounding.summary()), "round": out.round,
                "writer_model": self.writer, "reviewer_model": self.reviewer if row["review"] else None,
                "review": json.dumps(row["review"]) if row["review"] is not None else None,
                "status": row["status"], "eval_overlap": row["eval_overlap"], "run_id": self.run.id})
            counts[row["status"]] = counts.get(row["status"], 0) + 1
            self.run.count(f"prompts_{row['status']}")
        return counts


async def _generate(s: Settings, db: Database, run: RunTracker, client: LLMClient) -> dict[str, Any]:
    gen = PromptGenerator(s, db, run, client)
    cfg = s.prompts
    limit = s.limit_generating or math.inf
    work = [(p, p.missing) for p in plan(s, db) if p.missing and p.rounds < cfg.max_rounds]
    stats: dict[str, Any] = {"items_open": len(work), "items_done": 0, "items_failed": 0, "written": 0,
                             "accepted": 0, "rejected": 0, "duplicate": 0, "eval_overlap": 0}
    log.info("%d unit(s) have open slots; writing up to %s prompts with %s, reviewed by %s", len(work),
             "all" if limit == math.inf else int(limit), gen.writer, gen.reviewer)
    queue = list(work)
    written = 0
    while queue and written < limit:
        wave = []
        while queue and len(wave) < max(1, s.generate.concurrency) and written < limit:
            p, slots = queue.pop(0)
            take = slots[: int(min(len(slots), limit - written))]
            written += len(take)
            wave.append(gen.item(p, take))
        for fut in asyncio.as_completed(wave):
            out = await fut
            if out.error:
                stats["items_failed"] += 1
                log.warning("prompts for %s failed: %s", out.plan.id, out.error)
                continue
            for k, n in gen.save(out).items():
                stats[k] = stats.get(k, 0) + n
            stats["written"] += len(out.rows)
            stats["items_done"] += 1
        run.flush()
    return stats


def prepare(db: Database) -> dict[str, Any]:
    """The indexes grounding needs: FTS5 over chunks and the Central symbol table."""
    rebuilt = fts.refresh(db)
    return {"fts_rebuilt": rebuilt, **symbols.build(db)}


def run(s: Settings, db: Database, run_: RunTracker) -> dict[str, Any]:
    check_models(s)
    s.require("llm_api_key")
    prep = prepare(db)
    client = LLMClient(s, s.cache_dir / "llm")
    stats = asyncio.run(_generate(s, db, run_, client))
    stats["files"] = write_outputs(s, db)
    stats["plan"] = {k: v for k, v in summary(plan(s, db), s.prompts).items() if k != "nodes"}
    run_.stats.update({k: v for k, v in stats.items() if isinstance(v, int)})
    return {**prep, **stats}


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _file_hash(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def write_outputs(s: Settings, db: Database) -> dict[str, str]:
    """accepted.jsonl (the hand-off to the answer harness), rejected.jsonl, coverage.json, manifest.json."""
    out = s.prompts_dir
    rows = db.query("SELECT * FROM prompts WHERE set_name = ? ORDER BY id", (s.prompts.set_name,))

    def record(r: Any) -> dict[str, Any]:
        g = json.loads(r["grounding"] or "{}")
        ctx = json.loads(r["context"]) if r["context"] else None
        edge = ctx.pop("edge", None) if isinstance(ctx, dict) and "edge" in ctx else None
        kind = r["kind"] or ("codebase" if r["context_mode"] == "codebase" else "single")
        return {"id": f"p{r['id']}", "set": r["set_name"], "kind": kind, "unit": r["unit_id"] or f"item:{r['ref']}",
                "task_type": r["task_type"], "difficulty": r["difficulty"], "context_mode": r["context_mode"],
                "prompt": r["prompt"], "ref": r["ref"], "node": r["node_id"], "covers": json.loads(r["covers"]),
                "edge": edge, "context": ctx or None, "codebase_state_id": r["codebase_state_id"],
                "grounding_urls": g.get("urls", []), "symbols": g.get("symbols", []),
                "review": json.loads(r["review"]) if r["review"] else None, "status": r["status"],
                "round": r["round"], "writer_model": r["writer_model"], "reviewer_model": r["reviewer_model"]}

    accepted = [record(r) for r in rows if r["status"] == "accepted" and r["eval_overlap"] is None]
    _write_jsonl(out / "accepted.jsonl", accepted)
    _write_jsonl(out / "rejected.jsonl", [record(r) for r in rows if r["status"] != "accepted"])
    plans, pool = plan_with_pool(s, db)
    planned_covers: dict[str, int] = {}
    for p in plans:
        for ref in p.covers:
            planned_covers[ref] = planned_covers.get(ref, 0) + len(p.slots)
    accepted_covers: dict[str, int] = {}
    for a in accepted:
        for ref in a["covers"]:
            accepted_covers[ref] = accepted_covers.get(ref, 0) + 1
    single = {p.ref: p for p in plans if p.kind == "single"}
    coverage = {"set": s.prompts.set_name, **summary(plans, s.prompts, pool), "items": [
        {"ref": ref, "priority": (single[ref].item["priority"] if ref in single else None),
         "budget": len(single[ref].slots) if ref in single else 0,
         "missing": len(single[ref].missing) if ref in single else 0,
         "rounds": single[ref].rounds if ref in single else 0,
         "planned_covers": planned_covers.get(ref, 0), "accepted_covers": accepted_covers.get(ref, 0)}
        for ref in sorted(planned_covers)]}
    (out / "coverage.json").write_text(json.dumps(coverage, indent=1) + "\n", encoding="utf-8")
    graph_path = s.path(s.graph.path)
    graph_version = json.loads(graph_path.read_text(encoding="utf-8")).get("schema_version") \
        if graph_path.is_file() else None
    counts: dict[str, dict[str, int]] = {}
    for r in rows:
        kind = r["kind"] or ("codebase" if r["context_mode"] == "codebase" else "single")
        counts.setdefault(kind, {})[r["status"]] = counts.setdefault(kind, {}).get(r["status"], 0) + 1
    manifest = {"set": s.prompts.set_name,
                "graph": {"file": s.graph.path, "schema_version": graph_version, "sha256": _file_hash(graph_path)},
                "pool": ({k: v for k, v in coverage.get("pool", {}).items() if k in ("file", "sha256", "generated_at",
                                                                                      "schema_version")} or None),
                "models": {"writer": s.writer_model, "reviewer": s.prompt_reviewer_model},
                "templates": {k: load_prompt(v).version for k, v in
                              (("single", "prompt_writer"), ("multi", "prompt_writer_multi"),
                               ("codebase", "prompt_writer_codebase"), ("reviewer", "prompt_reviewer"))},
                "config": s.prompts.model_dump(mode="json"), "accepted": len(accepted), "by_kind": counts}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    rel = lambda p: str(p.relative_to(s.data_root))  # noqa: E731
    return {"accepted": rel(out / "accepted.jsonl"), "rejected": rel(out / "rejected.jsonl"),
            "coverage": rel(out / "coverage.json"), "manifest": rel(out / "manifest.json")}
