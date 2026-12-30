"""Progress report: a short terminal summary and a single-file reports/report.html.

Everything is read from data/pipeline.db, so the report can be rebuilt at any
time (`sftgen report`) and is refreshed after every command. After every command
the report also gets a *This run* section (the runs it started and what changed),
and its content is kept as data in reports/history/: report.html has a picker for
earlier reports, and reports/compare.html compares any two (see report_history.py).
"""

from __future__ import annotations

import html
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from balpipe_common.config import Settings
from balpipe_common.db import Database
from balpipe_common.ids import utc_now_iso

log = logging.getLogger(__name__)

SOURCE_LABELS = {"bbe": "Ballerina by Example", "spec": "Language spec 2024R1", "learn": "Learn docs",
                 "central": "Ballerina Central", "github": "GitHub modules"}


@dataclass
class ReportData:
    generated_at: str
    sources: list[str]
    pages: dict[str, dict[str, int]]                # source -> status -> n
    failed_pages: list[dict[str, Any]]
    chunks: dict[str, dict[str, int]]               # source -> status -> n
    questions_by_source: dict[str, int]
    questions_by_category: dict[str, int]
    questions_by_difficulty: dict[str, int]
    question_status: dict[str, int]
    answer_status: dict[str, int]                   # validation
    runs: list[dict[str, Any]]
    usage: list[dict[str, Any]]
    samples: list[dict[str, Any]]
    limits: dict[str, Any] = field(default_factory=dict)
    coverage: dict[str, Any] | None = None  # knowledge-graph coverage (graph/coverage.py)
    swan_lake: str = ""
    repos: dict[str, Any] | None = None     # collect-repos (ballerinascraper/repos.py)
    eval_set: dict[str, Any] | None = None  # build-eval (sftgen/eval/bbe.py) and decontamination
    prompts: dict[str, Any] | None = None   # plan-prompts / generate-prompts (sftgen/generate/prompts.py)
    answers: dict[str, Any] | None = None   # answer-prompts (sftgen/generate/responses.py)
    codebases: dict[str, Any] | None = None  # codebases build/verify/attach (sftgen/codebases/)
    baselines: dict[str, Any] | None = None  # eval set v2 and eval runs (sftgen/eval/runner.py)
    corpus: dict[str, Any] | None = None     # corpus + mine-fixes (sftgen/corpus/)
    dataset: dict[str, Any] | None = None    # assemble (sftgen/assemble/): card.json of the current version
    this_run: dict[str, Any] | None = None   # the command that wrote this report: its runs and the changes

    @property
    def total_pages(self) -> int:
        return sum(sum(v.values()) for v in self.pages.values())

    @property
    def total_questions(self) -> int:
        return sum(self.question_status.values())


def _grouped(rows: list[Any]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = defaultdict(dict)
    for r in rows:
        out[r[0]][r[1]] = r[2]
    return dict(out)


def collect(s: Settings, db: Database) -> ReportData:
    sources = [x for x in s.sources.order]
    pages = _grouped(db.query("SELECT source, status, COUNT(*) FROM pages GROUP BY 1, 2"))
    failed = [dict(r) for r in db.query(
        "SELECT source, url, status, error, fetched_at FROM pages WHERE status IN ('failed', 'blocked') "
        "ORDER BY updated_at DESC LIMIT 200")]
    chunks = _grouped(db.query("SELECT source, status, COUNT(*) FROM chunks GROUP BY 1, 2"))
    by = lambda col: {r[0]: r[1] for r in db.query(  # noqa: E731
        f"SELECT {col}, COUNT(*) FROM questions GROUP BY 1 ORDER BY 2 DESC")}
    runs = []
    for r in db.query("SELECT * FROM runs ORDER BY id DESC LIMIT 50"):
        d = dict(r)
        d["limits"] = json.loads(d.get("limits") or "{}")
        d["stats"] = json.loads(d.get("stats") or "{}")
        runs.append(d)
    usage = [dict(r) for r in db.query(
        "SELECT phase, GROUP_CONCAT(DISTINCT model) AS models, COUNT(*) AS calls, SUM(cached) AS cached, "
        "SUM(status = 'error') AS errors, SUM(prompt_tokens) AS prompt_tokens, "
        "SUM(completion_tokens) AS completion_tokens, SUM(cost_usd) AS cost_usd, "
        "SUM(cost_usd IS NULL AND cached = 0 AND status = 'ok') AS unpriced FROM llm_usage GROUP BY phase")]
    samples = [dict(r) for r in db.query(
        "SELECT q.question, a.answer, q.source_url, q.source, q.category, q.difficulty, a.status AS validation "
        "FROM questions q JOIN answers a ON a.question_id = q.id ORDER BY RANDOM() LIMIT ?", (s.report.samples,))]
    return ReportData(
        generated_at=utc_now_iso(), sources=sources, pages=pages, failed_pages=failed, chunks=chunks,
        questions_by_source=by("source"), questions_by_category=by("category"),
        questions_by_difficulty=by("difficulty"), question_status=by("status"),
        answer_status={r[0]: r[1] for r in db.query("SELECT status, COUNT(*) FROM answers GROUP BY 1")},
        runs=runs, usage=usage, samples=samples, limits=s.limits(), coverage=_coverage(db),
        swan_lake=s.sources.swan_lake, repos=_repos(db), eval_set=_eval(db), prompts=_prompts(s, db),
        answers=_answers(s, db), codebases=_codebases(s, db), baselines=_baselines(s, db),
        corpus=_corpus(s, db), dataset=_dataset(s),
    )


def _dataset(s: Settings) -> dict[str, Any] | None:
    from sftgen.assemble.build import card_data

    return card_data(s)


def _corpus(s: Settings, db: Database) -> dict[str, Any] | None:
    from sftgen.corpus.raw import manifest

    m = manifest(s)
    fixes = db.scalar("SELECT COUNT(*) FROM mined_fixes WHERE eval_overlap IS NULL") or 0
    if m is None and not fixes:
        return None
    by_repo = {r[0]: r[1] for r in db.query("SELECT full_name, COUNT(*) FROM mined_fixes GROUP BY 1 "
                                            "ORDER BY 2 DESC LIMIT 15")}
    samples = [dict(r) for r in db.query("SELECT full_name, message, lines_changed, touches_tests FROM mined_fixes "
                                         "ORDER BY substr(fix_hash, 1, 6) LIMIT 15")]
    mined_repos = db.scalar("SELECT COUNT(*) FROM kv WHERE key LIKE 'mined:%'") or 0
    with_tests = db.scalar("SELECT COUNT(*) FROM mined_fixes WHERE touches_tests = 1") or 0
    return {"manifest": m, "fixes": fixes, "by_repo": by_repo, "samples": samples, "mined_repos": mined_repos,
            "with_tests": with_tests}


def _baselines(s: Settings, db: Database) -> dict[str, Any] | None:
    suites = _grouped(db.query("SELECT suite, COALESCE(task_type, 'write_code'), COUNT(*) FROM eval_items "
                               "WHERE status = 'active' AND prompt IS NOT NULL GROUP BY 1, 2"))
    bench = _grouped(db.query("SELECT suite, status, COUNT(*) FROM benchmark_problems GROUP BY 1, 2"))
    if not suites and not bench:
        return None
    from sftgen.eval.runner import summary

    runs = []
    for r in db.query("SELECT * FROM eval_runs ORDER BY id"):
        sm = summary(db, r["id"], s.eval_.ks)
        runs.append({**dict(r), "summary": sm,
                     "scored": db.scalar("SELECT COUNT(*) FROM eval_results WHERE eval_run_id = ?", (r["id"],))})
    refs = sorted({ref for r in runs for ref in r["summary"]["refs"]})
    return {"suites": suites, "bench": bench, "runs": runs, "refs": refs, "ks": s.eval_.ks}


def _codebases(s: Settings, db: Database) -> dict[str, Any] | None:
    if not db.scalar("SELECT COUNT(*) FROM codebases"):
        return None
    status = {r[0]: r[1] for r in db.query("SELECT status, COUNT(*) FROM codebases GROUP BY 1")}
    rows = [dict(r) for r in db.query(
        "SELECT id, full_name, root, split, file_count, tokens, has_tests, nodes, items FROM codebases "
        "WHERE status = 'active' ORDER BY split DESC, id")]
    states = {}
    for r in db.query("SELECT codebase_id, kind, verify_status FROM codebase_states WHERE status = 'active'"):
        states.setdefault(r["codebase_id"], {})[r["kind"]] = r["verify_status"]
    by_kind = _grouped(db.query("SELECT kind, verify_status, COUNT(*) FROM codebase_states WHERE status = 'active' "
                                "GROUP BY 1, 2"))
    prompts = {r[0]: r[1] for r in db.query(
        "SELECT st.kind, COUNT(*) FROM prompts p JOIN codebase_states st ON st.id = p.codebase_state_id "
        "WHERE p.set_name = ? GROUP BY 1", (s.prompts.set_name,))}
    rejected = [dict(r) for r in db.query("SELECT id, verify_detail FROM codebases WHERE status = 'rejected' "
                                          "ORDER BY updated_at DESC LIMIT 15")]
    return {"status": status, "rows": rows, "states": states, "by_kind": by_kind, "prompts": prompts,
            "rejected": rejected}


def _answers(s: Settings, db: Database) -> dict[str, Any] | None:
    set_name = s.prompts.set_name
    total = db.scalar("SELECT COUNT(*) FROM responses WHERE set_name = ?", (set_name,))
    if not total:
        return None
    status = {r[0]: r[1] for r in db.query("SELECT status, COUNT(*) FROM responses WHERE set_name = ? GROUP BY 1",
                                            (set_name,))}
    first_try = db.scalar("SELECT COUNT(*) FROM responses WHERE set_name = ? AND status != 'failed' AND repaired = 0",
                          (set_name,))
    repaired = db.scalar("SELECT COUNT(*) FROM responses WHERE set_name = ? AND repaired = 1", (set_name,))
    by_task = _grouped(db.query("SELECT p.task_type, r.status, COUNT(*) FROM responses r JOIN prompts p "
                                "ON p.id = r.prompt_id WHERE r.set_name = ? GROUP BY 1, 2", (set_name,)))
    attempts = {str(r[0]): r[1] for r in db.query("SELECT attempts, COUNT(*) FROM responses WHERE set_name = ? "
                                                  "GROUP BY 1 ORDER BY 1", (set_name,))}
    reasons: dict[str, int] = {}
    errors: dict[str, int] = {}
    for r in db.query("SELECT a.checks FROM attempts a JOIN prompts p ON p.id = a.prompt_id WHERE p.set_name = ? "
                      "AND a.status = 'fail'", (set_name,)):
        c = json.loads(r["checks"])
        reasons[c.get("reason") or "?"] = reasons.get(c.get("reason") or "?", 0) + 1
        for e in c.get("errors", [])[:3]:
            msg = re.sub(r"'[^']*'", "'…'", e.get("message", ""))[:90]
            errors[msg] = errors.get(msg, 0) + 1
    pairs = db.scalar("SELECT COUNT(*) FROM preference_pairs pp JOIN prompts p ON p.id = pp.prompt_id "
                      "WHERE p.set_name = ?", (set_name,))
    failed = [dict(r) for r in db.query(
        "SELECT p.id, p.ref, p.task_type, a.feedback FROM responses r JOIN prompts p ON p.id = r.prompt_id "
        "JOIN attempts a ON a.id = r.attempt_id WHERE r.set_name = ? AND r.status = 'failed' ORDER BY p.id LIMIT 25",
        (set_name,))]
    return {"set": set_name, "total": total, "status": status, "first_try": first_try or 0,
            "repaired": repaired or 0, "by_task": by_task, "attempts": attempts,
            "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
            "errors": dict(sorted(errors.items(), key=lambda kv: -kv[1])[:10]), "pairs": pairs or 0,
            "failed": failed, "overlap": db.scalar("SELECT COUNT(*) FROM responses WHERE set_name = ? AND "
                                                   "eval_overlap IS NOT NULL", (set_name,)) or 0}


def _prompts(s: Settings, db: Database) -> dict[str, Any] | None:
    set_name = s.prompts.set_name
    if not db.scalar("SELECT COUNT(*) FROM prompts WHERE set_name = ?", (set_name,)):
        return None
    plan_summary = None
    try:
        from sftgen.plan.planner import plan, summary

        plan_summary = summary(plan(s, db), s.prompts)
    except Exception as exc:  # the report never fails on the plan
        log.warning("prompt plan not shown: %s", exc)
    status = {r[0]: r[1] for r in db.query("SELECT status, COUNT(*) FROM prompts WHERE set_name = ? "
                                            "AND context_mode = 'standalone' GROUP BY 1", (set_name,))}
    codebase = db.scalar("SELECT COUNT(*) FROM prompts WHERE set_name = ? AND context_mode = 'codebase'",
                         (set_name,)) or 0
    matrix = _grouped(db.query("SELECT task_type, difficulty, COUNT(*) FROM prompts WHERE set_name = ? "
                               "AND status = 'accepted' AND context_mode = 'standalone' GROUP BY 1, 2", (set_name,)))
    scores: dict[str, list[int]] = {}
    reasons: dict[str, int] = {}
    for r in db.query("SELECT review, status FROM prompts WHERE set_name = ? AND review IS NOT NULL", (set_name,)):
        rv = json.loads(r["review"])
        for k in ("on_item", "answerable", "clear", "realistic", "task_fit"):
            if isinstance(rv.get(k), int):
                scores.setdefault(k, []).append(rv[k])
        if r["status"] == "rejected":
            why = (rv.get("reason") or rv.get("filter") or "no reason").strip().rstrip(".")[:90]
            reasons[why] = reasons.get(why, 0) + 1
    samples = [dict(r) for r in db.query(
        "SELECT id, ref, task_type, difficulty, prompt, review, grounding, COALESCE(kind, 'single') AS kind "
        "FROM prompts WHERE set_name = ? AND status = 'accepted' AND eval_overlap IS NULL "
        "AND (unit_id IS NOT NULL OR context_mode = 'standalone') ORDER BY substr(prompt_hash, 1, 8) LIMIT 100",
        (set_name,))]
    models = db.one("SELECT GROUP_CONCAT(DISTINCT writer_model) AS w, GROUP_CONCAT(DISTINCT reviewer_model) AS r "
                    "FROM prompts WHERE set_name = ?", (set_name,))
    return {"set": set_name, "plan": plan_summary, "status": status, "matrix": matrix, "codebase": codebase,
            "scores": {k: round(sum(v) / len(v), 2) for k, v in scores.items() if v},
            "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])[:12]), "samples": samples,
            "writer": models["w"] if models else None, "reviewer": models["r"] if models else None}


def _eval(db: Database) -> dict[str, Any] | None:
    if not db.scalar("SELECT COUNT(*) FROM eval_items WHERE status = 'active'"):
        return None
    from balpipe_common.decontam import overlap_counts

    items = db.query("SELECT * FROM eval_items WHERE status = 'active' ORDER BY id")
    verify = _grouped(db.query("SELECT verify_mode, COALESCE(verify_status, 'not_checked'), COUNT(*) "
                               "FROM eval_items WHERE status = 'active' GROUP BY 1, 2"))
    refs = {ref for r in items for ref in json.loads(r["covers"])}
    problems = [dict(r) for r in db.query(
        "SELECT id, verify_mode, verify_status, verify_detail FROM eval_items WHERE status = 'active' "
        "AND verify_status NOT IN ('pass', 'skipped') ORDER BY verify_status, id LIMIT 60")]
    exports = {}
    for cmd in ("export", "export-sft"):
        row = db.one("SELECT stats FROM runs WHERE command = ? AND status = 'succeeded' ORDER BY id DESC LIMIT 1",
                     (cmd,))
        if row:
            st = json.loads(row["stats"] or "{}")
            exports[cmd] = {k: st[k] for k in ("eval_overlap_dropped", "eval_overlap_in_export") if k in st}
    overlap_by_source = {r[0]: r[1] for r in db.query(
        "SELECT p.source, COUNT(*) FROM chunks c JOIN pages p ON p.id = c.page_id "
        "WHERE c.eval_overlap IS NOT NULL GROUP BY 1 ORDER BY 2 DESC")}
    return {
        "version": items[0]["version"], "commit": items[0]["commit_sha"], "items": len(items),
        "by_category": dict(sorted({c: sum(1 for r in items if r["category"] == c)
                                    for c in {r["category"] for r in items}}.items(), key=lambda kv: -kv[1])),
        "verify": verify, "problems": problems, "with_covers": sum(1 for r in items if json.loads(r["covers"])),
        "refs": len(refs), "fingerprints": int(db.scalar("SELECT COUNT(*) FROM fingerprints") or 0),
        "overlap": overlap_counts(db), "overlap_by_source": overlap_by_source, "exports": exports,
    }


def _repos(db: Database) -> dict[str, Any] | None:
    if not db.scalar("SELECT COUNT(*) FROM repos"):
        return None
    groups = _grouped(db.query("SELECT grp, status, COUNT(*) FROM repos GROUP BY 1, 2"))
    files = _grouped(db.query(
        "SELECT r.grp, f.status, COUNT(*) FROM repo_files f JOIN repos r ON r.id = f.repo_id "
        "WHERE f.kind = 'bal' GROUP BY 1, 2"))
    kept = {r[0]: (r[1], r[2] or 0, r[3] or 0) for r in db.query(
        "SELECT r.grp, COUNT(*), SUM(LENGTH(f.text)), SUM(f.generated) FROM repo_files f "
        "JOIN repos r ON r.id = f.repo_id WHERE f.kind = 'bal' AND f.status = 'kept' GROUP BY 1")}
    licences = {r[0] or "none": r[1] for r in db.query(
        "SELECT spdx, COUNT(*) FROM repos WHERE status = 'collected' GROUP BY 1 ORDER BY 2 DESC")}
    verdicts = {r[0] or "—": r[1] for r in db.query("SELECT verdict, COUNT(*) FROM repos GROUP BY 1 ORDER BY 2 DESC")}
    check = [dict(r) for r in db.query(
        "SELECT full_name, grp, spdx_reported, licence_note FROM repos WHERE status = 'licence_check' "
        "ORDER BY priority, stars DESC LIMIT 25")]
    failed = [dict(r) for r in db.query(
        "SELECT full_name, grp, error FROM repos WHERE status = 'failed' ORDER BY updated_at DESC LIMIT 25")]
    projects = db.scalar("SELECT COUNT(*) FROM repo_files f JOIN repos r ON r.id = f.repo_id "
                         "WHERE f.kind = 'toml' AND r.status = 'collected' AND f.distribution LIKE '2201.%'")
    return {"groups": groups, "files": files, "kept": kept, "licences": licences, "verdicts": verdicts,
            "check": check, "failed": failed, "swan_lake_projects": projects or 0}


# --------------------------------------------------------------------------- #
# Terminal
# --------------------------------------------------------------------------- #
def _coverage(db: Database) -> dict[str, Any] | None:
    from sftgen.graph.coverage import coverage_summary

    return coverage_summary(db)


def terminal_summary(d: ReportData, report_path: Path) -> str:
    def kv(m: dict[str, int]) -> str:
        return ", ".join(f"{k} {v}" for k, v in m.items()) or "none"

    usable = {src: st.get("chunked", 0) for src, st in d.pages.items()}
    failed = sum(st.get("failed", 0) + st.get("blocked", 0) for st in d.pages.values())
    active_chunks = {src: sum(n for k, n in st.items() if k != "stale") for src, st in d.chunks.items()}
    qs = d.question_status
    cost = sum(u["cost_usd"] or 0 for u in d.usage)
    tokens = sum((u["prompt_tokens"] or 0) + (u["completion_tokens"] or 0) for u in d.usage)
    lines = [
        "",
        "── Summary " + "─" * 49,
        f"Pages      {d.total_pages} total, {failed} failed  |  usable: " + kv({k: usable.get(k, 0) for k in d.sources
                                                                                if k in d.pages}),
        f"Chunks     {sum(active_chunks.values())}  |  " + kv({k: active_chunks.get(k, 0) for k in d.sources
                                                                 if k in active_chunks}),
        f"Questions  {d.total_questions}  |  pending {qs.get('pending', 0)}, answered {qs.get('answered', 0)}, "
        f"failed {qs.get('failed', 0)}",
        f"Validation {kv(d.answer_status)}",
        *([f"Graph      grounded {d.coverage['grounded']:,}/{d.coverage['items']:,} items "
           f"(core {d.coverage['by_priority'].get('core', {}).get('grounded', 0)}/"
           f"{d.coverage['by_priority'].get('core', {}).get('items', 0)}) · graph {d.coverage['graph_version']}"]
          if d.coverage else []),
        *([_repos_line(d.repos)] if d.repos else []),
        *([_eval_line(d.eval_set)] if d.eval_set else []),
        *([_prompts_line(d.prompts)] if d.prompts else []),
        *([_answers_line(d.answers)] if d.answers else []),
        *([_codebases_line(d.codebases)] if d.codebases else []),
        *([_baselines_line(d.baselines)] if d.baselines else []),
        *([_corpus_line(d.corpus)] if d.corpus else []),
        *([_dataset_line(d.dataset)] if d.dataset else []),
        f"LLM usage  {tokens:,} tokens, ${cost:.4f}" + ("" if d.usage else " (no calls yet)"),
        *(_this_run_lines(d.this_run) if d.this_run else []),
        f"Report     {report_path}",
        "─" * 60,
    ]
    return "\n".join(lines)


def _this_run_lines(t: dict[str, Any]) -> list[str]:
    lines = []
    if t.get("previous_at"):
        ch = ", ".join(f"{k} {'+' if v > 0 else ''}{v:,}" for k, v in t["delta"].items()) or "no change"
        lines.append(f"Changes    since {t['previous_at'].replace('T', ' ')[:19]}: {ch}")
    if t.get("saved"):
        lines.append(f"Saved      {t['saved']}")
        lines.append(f"Compare    {t['index']}")
    return lines


def _this_run_html(d: ReportData) -> list[str]:
    t = d.this_run
    if not t:
        return []
    runs = [[str(r["id"]), _e(r["command"]), _e(r["status"]) + (f'<div class="err">{_e(r.get("error"))}</div>'
                                                                 if r.get("error") else ""),
             f'{r["duration_s"]:.1f}s' if r.get("duration_s") is not None else "—", _e(_fmt_stats(r["stats"]))]
            for r in t["runs"]]
    if t.get("previous_at"):
        changes = (_table(["Metric", "Before", "Now", "Change"], [
            [_e(k), f"{t['metrics'].get(k, 0) - v:,}", f"{t['metrics'].get(k, 0):,}",
             f'{"+" if v > 0 else ""}{v:,}'] for k, v in t["delta"].items()], numeric={1, 2, 3})
            if t["delta"] else '<p class="muted">No change in the headline numbers.</p>')
        changes = f'<h3>Changes since the previous report ({_e(t["previous_at"].replace("T", " ")[:19])})</h3>{changes}'
    else:
        changes = '<p class="muted">First saved report: nothing to compare with yet.</p>'
    status = "succeeded" if not t["exit_code"] else f"failed (exit code {t['exit_code']})"
    return [
        f"<h2>This run: sftgen {_e(t['command'])}</h2>",
        f'<div class="card"><p>Finished {_e(t["at"].replace("T", " ")[:19])} · {_e(status)} · '
        '<a href="compare.html">compare reports</a></p>'
        + (_table(["#", "Command", "Status", "Duration", "Processed"], runs, numeric={0}) if runs
           else '<p class="muted">No pipeline run (report only).</p>')
        + changes + "</div>",
    ]


def _repos_line(r: dict[str, Any]) -> str:
    collected = sum(v.get("collected", 0) for v in r["groups"].values())
    total = sum(sum(v.values()) for v in r["groups"].values())
    kept = sum(v[0] for v in r["kept"].values())
    tokens = sum(v[1] for v in r["kept"].values()) // 4
    check = sum(v.get("licence_check", 0) for v in r["groups"].values())
    return (f"Repos      {collected}/{total} collected, {check} need a licence check  |  "
            f"{kept:,} unique .bal files, ~{tokens / 1e6:.1f}M tokens")


def _pct(n: int, total: int) -> str:
    return f"{100 * n / total:.0f}%" if total else "—"


def _corpus_line(c: dict[str, Any]) -> str:
    m = c["manifest"] or {}
    head = (f"Corpus     {m.get('version')}: {m.get('files', 0):,} files, ~{m.get('tokens', 0) / 1e6:.1f}M tokens "
            f"(weighted {m.get('weighted_tokens', 0) / 1e6:.1f}M) from {m.get('repos', 0)} repos" if m
            else "Corpus     not exported yet")
    return f"{head}  |  mined fixes {c['fixes']} from {c['mined_repos']} repos"


def _dataset_line(c: dict[str, Any]) -> str:
    st = c["stats"]
    return (f"Dataset    {c['version']}: train {st['train']:,}, eval {st['eval']:,}, DPO pairs {st['dpo_pairs']:,}, "
            f"CPT ~{st['cpt_tokens'] / 1e6:.1f}M tokens  |  {c['gaps']['items']:,} items under budget · "
            f"eval overlap {st['eval_overlap_in_export']}")


def _baselines_line(b: dict[str, Any]) -> str:
    items = sum(sum(v.values()) for v in b["suites"].values())
    pending = sum(v.get("pending", 0) for v in b["bench"].values())
    runs = ", ".join(f"{r['label']} ({r['mode']}, {r['status']})" for r in b["runs"]) or "none yet"
    return f"Eval v2    {items} items with prompts, {pending} benchmark problems to translate  |  runs: {runs}"


def _codebases_line(c: dict[str, Any]) -> str:
    ok = sum(v.get("pass", 0) for v in c["by_kind"].values())
    total = sum(sum(v.values()) for v in c["by_kind"].values())
    n_eval = sum(1 for r in c["rows"] if r["split"] == "eval")
    return (f"Codebases  {c['status'].get('active', 0)} active ({n_eval} eval) of "
            f"{sum(c['status'].values())} tried  |  states verified {ok}/{total}, "
            f"codebase prompts {sum(c['prompts'].values())}")


def _answers_line(a: dict[str, Any]) -> str:
    st, t = a["status"], a["total"]
    ok = st.get("verified", 0) + st.get("judged", 0)
    return (f"Answers    {a['set']}: {ok}/{t} pass ({_pct(ok, t)}; first try {_pct(a['first_try'], t)}, "
            f"after repair {a['repaired']})  |  verified {st.get('verified', 0)}, judged {st.get('judged', 0)}, "
            f"failed {st.get('failed', 0)}, pairs {a['pairs']}")


def _prompts_line(p: dict[str, Any]) -> str:
    st = p["status"]
    plan = p["plan"] or {}
    return (f"Prompts    {p['set']}: {st.get('accepted', 0)} accepted / {plan.get('budget', '?')} planned "
            f"({plan.get('missing', '?')} open)  |  rejected {st.get('rejected', 0)}, duplicate "
            f"{st.get('duplicate', 0)}, eval overlap {st.get('eval_overlap', 0)}"
            + (f"; codebase tasks {p['codebase']}" if p.get("codebase") else ""))


def _eval_line(e: dict[str, Any]) -> str:
    passed = sum(v.get("pass", 0) for v in e["verify"].values())
    checked = sum(n for v in e["verify"].values() for k, n in v.items() if k not in ("skipped", "not_checked"))
    o = e["overlap"]
    return (f"Eval set   {e['version']}: {e['items']} BBE items, {passed}/{checked} pass bal run/build  |  "
            f"held out: {o['chunks_overlap']} chunks, {o['questions_overlap']} questions, "
            f"{o['repo_files_overlap']} repo files")


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #
CSS = """
:root{--bg:#f7f7f5;--card:#fff;--text:#1d1d1b;--muted:#6b6b66;--line:#e4e4df;--bar:#2f6fde;--bar2:#16a34a;
--bad:#c2410c;--code:#f1f1ee}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--text:#ececea;--muted:#a3a39e;--line:#33332f;
--bar:#5b8def;--bar2:#34c46a;--bad:#f0844a;--code:#262624}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}h1{font-size:24px;margin:0 0 4px}
h2{font-size:18px;margin:32px 0 12px}h3{font-size:15px;margin:0 0 8px}.muted{color:var(--muted)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.kpi{font-size:26px;font-weight:650}.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}.scroll{overflow-x:auto}
.bar{display:grid;grid-template-columns:160px 1fr 48px;gap:8px;align-items:center;margin:4px 0;font-size:14px}
.track{background:var(--code);border-radius:4px;height:14px}.fill{background:var(--bar);height:14px;border-radius:4px}
.fill.alt{background:var(--bar2)}.err{color:var(--bad);word-break:break-word}.url{word-break:break-all}
pre{background:var(--code);padding:10px;border-radius:8px;overflow-x:auto;font-size:13px}
.qa{margin-bottom:12px}.tag{display:inline-block;font-size:12px;padding:1px 8px;border:1px solid var(--line);
border-radius:99px;margin-right:4px;color:var(--muted)}code{font-size:13px}
"""


def _e(x: Any) -> str:
    return html.escape("" if x is None else str(x))


def _bars(data: dict[str, int], labels: dict[str, str] | None = None, alt: bool = False) -> str:
    if not data:
        return '<p class="muted">No data yet.</p>'
    top = max(data.values()) or 1
    rows = [f'<div class="bar"><span>{_e((labels or {}).get(k, k))}</span><div class="track"><div class="fill'
            f'{" alt" if alt else ""}" style="width:{100 * v / top:.1f}%"></div></div><span class="n">{v}</span></div>'
            for k, v in data.items()]
    return "".join(rows)


def _table(headers: list[str], rows: list[list[Any]], numeric: set[int] | None = None) -> str:
    numeric = numeric or set()
    head = "".join(f'<th{" class=n" if i in numeric else ""}>{_e(h)}</th>' for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(f'<td{" class=n" if i in numeric else ""}>{c}</td>' for i, c in enumerate(r))
                   + "</tr>" for r in rows)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _render_answer(text: str) -> str:
    """Minimal Markdown: code fences -> <pre>, other text escaped with line breaks."""
    out = []
    for i, part in enumerate(re.split(r"```[\w+-]*\n?", text)):
        if i % 2:
            out.append(f"<pre><code>{_e(part.rstrip())}</code></pre>")
        elif part.strip():
            out.append("<p>" + _e(part.strip()).replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>")
    return "".join(out)


def _fmt_stats(stats: dict[str, Any]) -> str:
    return ", ".join(f"{k} {v}" for k, v in stats.items() if not isinstance(v, (dict, list))) or "—"


def _coverage_html(d: ReportData) -> list[str]:
    c = d.coverage
    if not c:
        return ["<h2>Knowledge graph coverage</h2>",
                '<div class="card"><p class="muted">Not synced yet: run <code>sftgen graph sync</code> '
                "(it also runs after every scrape).</p></div>"]
    pct = lambda a, b: f"{100 * a / b:.0f}%" if b else "—"  # noqa: E731
    rows = []
    for p, v in c["by_priority"].items():
        n = v.get("items", 0)
        rows.append([_e(p), str(n), f"{v.get('grounded', 0)} ({pct(v.get('grounded', 0), n)})",
                     str(v.get("not_scraped", 0)), str(v.get("external_only", 0) + v.get("no_sources", 0)),
                     str(v.get("no_own_sources", 0)), str(v.get("with_questions", 0))])
    type_bars = {t: v["grounded"] for t, v in c["by_type"].items()}
    type_totals = ", ".join(f"{t} {v['items']}" for t, v in c["by_type"].items())
    missing = c["missing_core"]
    scrape_next = ", ".join(f"{k} {n}" for k, n in c["not_scraped_urls"].items()) or "none"
    return [
        "<h2>Knowledge graph coverage</h2>",
        f'<p class="muted">Graph {_e(c["graph_version"])} · Swan Lake pin {_e(d.swan_lake)}. An item is '
        "<b>grounded</b> when one of its sources (or its node's, if it has none) is a scraped page, or for the "
        "spec, a scraped section. <b>With questions</b> is approximate (questions from a grounding page or "
        "section) until prompts are tagged by item.</p>",
        '<div class="grid">' + "".join(
            f'<div class="card"><div class="muted">{_e(k)}</div><div class="kpi">{_e(v)}</div></div>' for k, v in [
                ("Items (active)", f"{c['items']:,}"), ("Grounded", f"{c['grounded']:,} ({pct(c['grounded'], c['items'])})"),
                ("Core grounded", f"{c['by_priority'].get('core', {}).get('grounded', 0)}/"
                                  f"{c['by_priority'].get('core', {}).get('items', 0)}"),
                ("With questions (approx.)", f"{c['with_questions']:,}")]) + "</div>",
        '<div class="card" style="margin-top:12px">' + _table(
            ["Priority", "Items", "Grounded", "Not scraped yet", "External / none", "No own sources",
             "With questions"], rows, numeric={1, 3, 4, 5, 6}) + "</div>",
        '<div class="two" style="margin-top:12px">',
        f'<div class="card"><h3>Grounded items by node type</h3>{_bars(type_bars)}'
        f'<p class="muted">Items per type: {_e(type_totals)}</p></div>',
        f'<div class="card"><h3>Source pages to scrape next</h3><p>{_e(scrape_next)}</p><p class="muted">Distinct '
        "item-source URLs not in the database yet, by kind. Raise <code>LIMIT_SCRAPE_PAGES</code> or widen the "
        "sources (module repos beyond the current set arrive in M3).</p></div>",
        "</div>",
        f'<h3 style="margin-top:16px">Core items not grounded ({c["missing_core_total"]}; first {len(missing)})</h3>',
        '<div class="card">' + (_table(["Item", "Node", "Status", "First scrapeable source"], [
            [f"<code>{_e(m['ref'])}</code>", _e(m["node_title"]), _e(m["status"]),
             f'<span class="url">{_e(m["url"] or "")}</span>'] for m in missing])
            if missing else '<p class="muted">Every core item is grounded.</p>') + "</div>",
    ]


def _repos_html(d: ReportData) -> list[str]:
    r = d.repos
    if not r:
        return ["<h2>Code repositories</h2>",
                '<div class="card"><p class="muted">None collected yet: run <code>sftgen collect-repos</code>.'
                "</p></div>"]
    rows = []
    for g in sorted(r["groups"], key=lambda g: ["platform", "guides", "wso2", "external", "manual"].index(g)
                    if g in ("platform", "guides", "wso2", "external", "manual") else 9):
        st, fs = r["groups"][g], r["files"].get(g, {})
        n, chars, gen = r["kept"].get(g, (0, 0, 0))
        rows.append([_e(g), str(sum(st.values())), str(st.get("collected", 0)), str(st.get("excluded", 0)),
                     str(st.get("licence_check", 0)), str(st.get("failed", 0)), f"{n:,}",
                     f"{fs.get('duplicate', 0) + fs.get('near_duplicate', 0):,}", f"{fs.get('legacy', 0):,}",
                     f"{gen:,}", f"{chars // 4 / 1e6:.2f}M"])
    check = r["check"]
    failed = r["failed"]
    return [
        "<h2>Code repositories</h2>",
        '<p class="muted">From <code>sftgen collect-repos</code>: blobless sparse snapshots pinned in '
        "<code>config/sources.lock.json</code>. Only repos whose LICENSE file reads as a permissive licence keep "
        "their files (<code>docs/licence-register.csv</code>). <b>Unique</b> = Swan Lake or unclassified "
        ".bal files left after exact and near-duplicate removal; earlier groups win. Generated files are "
        "counted in unique but flagged for down-weighting. Tokens ≈ characters ÷ 4.</p>",
        '<div class="card scroll">' + _table(
            ["Group", "Repos", "Collected", "Excluded", "Licence check", "Failed", "Unique .bal", "Duplicates",
             "Legacy (1.x)", "Generated", "Tokens"], rows, numeric=set(range(1, 11))) + "</div>",
        '<div class="two" style="margin-top:12px">',
        f'<div class="card"><h3>Licences of collected repos</h3>{_bars(r["licences"])}</div>',
        f'<div class="card"><h3>Licence verdicts (all repos seen)</h3>{_bars(r["verdicts"], alt=True)}'
        f'<p class="muted">Swan Lake projects (Ballerina.toml with distribution 2201.*): '
        f'{r["swan_lake_projects"]:,}</p></div>',
        "</div>",
        *([f'<h3 style="margin-top:16px">Need a licence check ({len(check)} shown)</h3>',
           '<div class="card scroll">' + _table(["Repo", "Group", "GitHub reports", "Why"], [
               [f'<span class="url">{_e(c["full_name"])}</span>', _e(c["grp"]), _e(c["spdx_reported"] or "none"),
                _e(c["licence_note"])] for c in check]) + "</div>",
           '<p class="muted">After reading the licence, set the row in docs/licence-register.csv to '
           "<code>safe</code> with notes starting <code>verified:</code>, or to <code>exclude</code>.</p>"]
          if check else []),
        *([f'<h3 style="margin-top:16px">Failed ({len(failed)} shown; retried next run)</h3>',
           '<div class="card scroll">' + _table(["Repo", "Group", "Error"], [
               [_e(f["full_name"]), _e(f["grp"]), f'<span class="err">{_e(f["error"])}</span>'] for f in failed])
           + "</div>"] if failed else []),
    ]


def _prompts_html(d: ReportData) -> list[str]:
    p = d.prompts
    if not p:
        return []
    plan = p["plan"] or {"nodes": {}}
    node_rows = [[_e(n), str(v["items"]), str(v["budget"]), str(v["accepted"]), str(v["missing"]),
                  str(v["given_up"])] for n, v in plan["nodes"].items()]
    diffs = ["beginner", "intermediate", "advanced"]
    tasks = sorted(p["matrix"])
    matrix_rows = [[_e(t), *[str(p["matrix"][t].get(dd, 0)) for dd in diffs], str(sum(p["matrix"][t].values()))]
                   for t in tasks]
    samples = []
    for sm in p["samples"]:
        rv = json.loads(sm["review"] or "{}")
        g = json.loads(sm["grounding"] or "{}")
        score = " · ".join(f"{k} {rv[k]}" for k in ("on_item", "answerable", "clear", "realistic", "task_fit")
                           if k in rv)
        samples.append(
            f'<div class="qa"><div><span class="tag">{_e(sm["kind"])}</span><span class="tag">{_e(sm["ref"])}</span>'
            f'<span class="tag">{_e(sm["task_type"])}'
            f'</span><span class="tag">{_e(sm["difficulty"])}</span><span class="tag">{_e(score)}</span></div>'
            f'{_render_answer(sm["prompt"])}<p class="muted">Grounding: '
            + _e(", ".join(g.get("urls", [])[:4]) or "none") + "</p></div>")
    st = p["status"]
    return [
        "<h2>Prompts</h2>",
        f'<p class="muted">Set <b>{_e(p["set"])}</b> from <code>sftgen generate-prompts</code>: planned per graph item '
        "(budget by priority, split over task types and the item's difficulties), written by "
        f"<code>{_e(p['writer'])}</code> from the item's grounding and reviewed by <code>{_e(p['reviewer'])}</code>. "
        "Files in <code>data/prompts/</code>.</p>",
        '<div class="grid">' + "".join(
            f'<div class="card"><div class="muted">{_e(k)}</div><div class="kpi">{_e(v)}</div></div>' for k, v in (
                ("Planned", plan.get("budget", "—")), ("Accepted", st.get("accepted", 0)),
                ("Open slots", plan.get("missing", "—")), ("Rejected", st.get("rejected", 0)),
                ("Duplicates", st.get("duplicate", 0)), ("Eval overlap", st.get("eval_overlap", 0)),
                ("Codebase tasks", p.get("codebase", 0)))) + "</div>",
        '<div class="two" style="margin-top:12px">',
        '<div class="card scroll"><h3>By node</h3>' + _table(
            ["Node", "Items", "Planned", "Accepted", "Open", "Given up"], node_rows, numeric={1, 2, 3, 4, 5}) + "</div>",
        '<div class="card scroll"><h3>Accepted by task and difficulty</h3>' + _table(
            ["Task", *diffs, "Total"], matrix_rows, numeric={1, 2, 3, 4}) + "</div>",
        "</div>",
        *([f'<div class="card scroll" style="margin-top:12px"><h3>By kind</h3>' + _table(
            ["Kind", "Units", "Planned", "Accepted", "Open", "Given up"],
            [[k, d["units"], d["budget"], d["accepted"], d["missing"], d["given_up"]]
             for k, d in plan["kinds"].items()], numeric={1, 2, 3, 4, 5}) + "</div>"] if plan.get("kinds") else []),
        '<div class="two" style="margin-top:12px">',
        f'<div class="card"><h3>Average review scores (1-5)</h3>{_bars(p["scores"])}</div>',
        '<div class="card"><h3>Why prompts were rejected</h3>'
        + (_bars(p["reasons"], alt=True) if p["reasons"] else '<p class="muted">None.</p>') + "</div>",
        "</div>",
        f'<details style="margin-top:12px"><summary><b>{len(samples)} accepted prompts</b> (a stable sample, '
        "for reading)</summary>" + "".join(samples) + "</details>",
    ]


def _corpus_html(d: ReportData) -> list[str]:
    c = d.corpus
    if not c:
        return []
    m = c["manifest"]
    parts = ["<h2>Raw corpus and mined fixes</h2>",
             '<p class="muted">From <code>sftgen corpus</code>: the kept copy of each Swan Lake <code>.bal</code> file '
             "from licence-safe repos, with eval overlaps and eval-split codebases removed; generated code stays with "
             "a lower sampling weight. <code>sftgen mine-fixes</code>: before/after pairs from fix commits in the "
             "repos' history (not built). Per-repo counts are in <code>docs/licence-register.csv</code> "
             "(<code>corpus_files</code>, <code>corpus_tokens</code>, <code>mined_fixes</code>); attribution in "
             "<code>data/corpus/&lt;version&gt;/ATTRIBUTION.md</code>.</p>"]
    if m:
        kpis = (("Files", f"{m['files']:,}"), ("Tokens", f"{m['tokens'] / 1e6:.1f}M"),
                ("Weighted tokens", f"{m['weighted_tokens'] / 1e6:.1f}M"), ("Repos", m["repos"]),
                ("Generated share", f"{100 * m['generated_tokens'] / max(1, m['tokens']):.0f}%"),
                ("Mined fixes", c["fixes"]))
        tok = lambda d_: {k: v["tokens"] for k, v in d_.items()}  # noqa: E731
        parts += [
            '<div class="grid">' + "".join(f'<div class="card"><div class="muted">{_e(k)}</div><div class="kpi">'
                                           f"{_e(v)}</div></div>" for k, v in kpis) + "</div>",
            '<div class="two" style="margin-top:12px">',
            f'<div class="card"><h3>Tokens by source group</h3>{_bars(tok(m["by_group"]))}</div>',
            f'<div class="card"><h3>Tokens by licence</h3>{_bars(tok(m["by_licence"]), alt=True)}</div>',
            "</div>",
            f'<div class="card" style="margin-top:12px"><h3>Left out (files)</h3>{_bars(m["left_out"], alt=True)}'
            "</div>"]
    if c["fixes"]:
        parts += [
            '<div class="two" style="margin-top:12px">',
            f'<div class="card"><h3>Mined fixes by repo (top 15)</h3>{_bars(c["by_repo"])}<p class="muted">'
            f'{c["fixes"]} fixes from {c["mined_repos"]} repos scanned; {c["with_tests"]} also changed tests.</p></div>',
            '<div class="card scroll"><h3>Sample fixes</h3>' + _table(["Repo", "Commit message", "Lines", "Tests"], [
                [_e(f["full_name"].split("/")[-1]), _e(f["message"][:100]), str(f["lines_changed"]),
                 "yes" if f["touches_tests"] else "no"] for f in c["samples"]], numeric={2}) + "</div>",
            "</div>"]
    return parts


def _dataset_html(d: ReportData) -> list[str]:
    c = d.dataset
    if not c:
        return []
    st = c["stats"]
    kpis = (("Train", f"{st['train']:,}"), ("Eval", f"{st['eval']:,}"), ("DPO pairs", f"{st['dpo_pairs']:,}"),
            ("CPT tokens", f"{st['cpt_tokens'] / 1e6:.1f}M"), ("Items under budget", f"{c['gaps']['items']:,}"),
            ("Eval overlap", st["eval_overlap_in_export"]))
    comp = c["composition"]
    prio_rows = [[_e(p), f"{b['items']:,}", f"{b['covered']:,}", f"{b['in_scope_covered']:,}/{b['in_scope']:,}",
                  f"{b['samples']:,}"] for p, b in sorted(c["priority"].items())]
    node_rows = [[f"<code>{_e(n['node'])}</code>", _e(n["priority"]), str(n["items"]), str(n["covered"]),
                  str(n["samples"])] for n in c["nodes"][:40]]
    return [
        f"<h2>Dataset {_e(c['version'])}</h2>",
        f'<p class="muted">From <code>sftgen assemble</code> ({_e(c["created_at"])}): prompt sets '
        f"{_e(', '.join(c['prompt_sets']))}, decontaminated, deduplicated ({st['duplicates']['exact']} exact, "
        f"{st['duplicates']['near']} near), balanced by graph item ({st['over_cap']:,} over the caps). Files and the "
        f"card are in <code>data/datasets/{_e(c['version'])}/</code>.</p>",
        '<div class="grid">' + "".join(f'<div class="card"><div class="muted">{_e(k)}</div><div class="kpi">{_e(v)}'
                                       "</div></div>" for k, v in kpis) + "</div>",
        '<div class="two" style="margin-top:12px">',
        f'<div class="card"><h3>Source</h3>{_bars(comp["source"])}</div>',
        f'<div class="card"><h3>Task type</h3>{_bars(comp["task_type"], alt=True)}</div>',
        "</div>",
        '<div class="two" style="margin-top:12px">',
        f'<div class="card"><h3>Difficulty</h3>{_bars(comp["difficulty"])}</div>',
        f'<div class="card"><h3>Verification</h3>{_bars(comp["verification"], alt=True)}</div>',
        "</div>",
        '<div class="two" style="margin-top:12px">',
        '<div class="card"><h3>Coverage by priority</h3>' + _table(
            ["Priority", "Items", "With samples", "In scope covered", "Samples"], prio_rows, numeric={1, 2, 4})
        + "</div>",
        '<div class="card scroll"><h3>Samples per node (top 40)</h3>' + _table(
            ["Node", "Priority", "Items", "With samples", "Samples"], node_rows, numeric={2, 3, 4}) + "</div>",
        "</div>"]


def _baselines_html(d: ReportData) -> list[str]:
    b = d.baselines
    if not b:
        return []
    suite_rows = [[_e(su), *[str(v.get(t, 0)) for t in ("write_code", "fix_code", "explain")], str(sum(v.values()))]
                  for su, v in sorted(b["suites"].items())]
    bench_rows = [[_e(su), *[str(v.get(x, 0)) for x in ("pending", "translated", "failed")]]
                  for su, v in sorted(b["bench"].items())]
    metrics = [f"pass@{k}" for k in b["ks"]]
    run_rows = []
    for r in b["runs"]:
        for su, v in r["summary"]["suites"].items():
            run_rows.append([f'#{r["id"]} {_e(r["label"])}', _e(r["model"]), _e(r["mode"]), _e(su), str(v["items"]),
                             *[f"{v[m]:.3f}" if v.get(m) is not None else "—" for m in metrics]])
    labels = [f'#{r["id"]} {r["label"]} ({r["mode"]})' for r in b["runs"]]
    map_rows = [[f'<span class="url">{_e(ref)}</span>',
                 *[(f'{r["summary"]["refs"][ref]:.2f}' if ref in r["summary"]["refs"] else "—") for r in b["runs"]]]
                for ref in b["refs"][:400]]
    return [
        "<h2>Eval set v2 and baselines</h2>",
        '<p class="muted">From <code>sftgen eval</code>: HumanEval and MBPP translated into Ballerina with '
        "<code>bal</code> tests (MIT; MBPP CC BY 4.0, attributed), eval-split codebase tasks, BBE eval prompts and "
        "ecosystem tasks per core node. <code>eval run</code> samples answers per item per model; mode "
        "<b>compile</b> = code compiled only, <b>test</b> = tests and programs run (<code>eval.run_tests</code>). "
        "pass@k uses the unbiased estimator. Never compare runs of different modes.</p>",
        '<div class="two">',
        '<div class="card scroll"><h3>Eval items with prompts</h3>' + _table(
            ["Suite", "write_code", "fix_code", "explain", "Total"], suite_rows, numeric={1, 2, 3, 4}) + "</div>",
        '<div class="card scroll"><h3>Benchmark translation</h3>' + (_table(
            ["Benchmark", "Pending", "Translated", "Failed"], bench_rows, numeric={1, 2, 3}) if bench_rows else
            '<p class="muted">Not fetched: run <code>sftgen eval fetch</code>.</p>') + "</div>",
        "</div>",
        '<div class="card scroll" style="margin-top:12px"><h3>Runs</h3>' + (_table(
            ["Run", "Model", "Mode", "Suite", "Items", *metrics], run_rows, numeric=set(range(4, 5 + len(metrics))))
            if run_rows else '<p class="muted">No baseline yet: <code>sftgen eval run --model base</code> and '
            "<code>--model teacher</code>.</p>") + "</div>",
        *([f'<h3 style="margin-top:16px">Per-item score map (pass@1 per graph item, {len(map_rows)} items)</h3>',
           '<div class="card scroll">' + _table(["Item", *[_e(x) for x in labels]], map_rows,
                                                numeric=set(range(1, 1 + len(labels)))) + "</div>"]
          if map_rows else []),
    ]


def _codebases_html(d: ReportData) -> list[str]:
    c = d.codebases
    if not c:
        return []
    kinds = ["compile_error", "unfinished_feature", "version_drift", "failing_test"]
    mark = {"pass": "✓", "fail": "✗", "skipped": "skipped", None: "—"}
    rows = [[_e(r["id"]), _e(r["split"]), f'<span class="url">{_e(r["full_name"])}/{_e(r["root"])}</span>',
             str(r["file_count"]), f'{r["tokens"]:,}', "yes" if r["has_tests"] else "no",
             str(len(json.loads(r["items"]))), *[mark.get(c["states"].get(r["id"], {}).get(k)) for k in kinds]]
            for r in c["rows"]]
    kind_rows = [[_e(k), *[str(c["by_kind"].get(k, {}).get(x, 0)) for x in ("pass", "fail", "skipped")],
                  str(c["prompts"].get(k, 0))] for k in kinds]
    return [
        "<h2>Codebase pool</h2>",
        '<p class="muted">From <code>sftgen codebases build</code>: Swan Lake projects from the collected repos that '
        "build with the pinned <code>bal</code>, tagged with graph items, each turned into states that are verified "
        "with the toolchain (a compile error must fail the build, a stubbed function must still build, a 1.x-style "
        "service must fail, a flipped operator must fail its tests: only with <code>codebases.run_tests</code>). "
        "<code>codebases attach</code> turns verified states of <b>train</b> codebases into prompts; <b>eval</b> "
        "codebases are kept for M8. Files in <code>data/codebases/</code>.</p>",
        '<div class="card scroll">' + _table(["Codebase", "Split", "Source", "Files", "Tokens", "Tests", "Items",
                                              *kinds], rows, numeric={3, 4, 6}) + "</div>",
        '<div class="card scroll" style="margin-top:12px"><h3>States</h3>' + _table(
            ["Kind", "Verified", "Failed", "Skipped", "Prompts"], kind_rows, numeric={1, 2, 3, 4}) + "</div>",
        *([f'<h3 style="margin-top:16px">Projects that did not build ({len(c["rejected"])} shown)</h3>',
           '<div class="card scroll">' + _table(["Project", "Build result"], [
               [_e(r["id"]), f'<span class="err">{_e((r["verify_detail"] or "")[:300])}</span>']
               for r in c["rejected"]]) + "</div>"] if c["rejected"] else []),
    ]


def _answers_html(d: ReportData) -> list[str]:
    a = d.answers
    if not a:
        return []
    st, t = a["status"], a["total"]
    ok = st.get("verified", 0) + st.get("judged", 0)
    statuses = ["verified", "judged", "failed"]
    task_rows = [[_e(task), *[str(v.get(x, 0)) for x in statuses], _pct(v.get("verified", 0) + v.get("judged", 0),
                                                                      sum(v.values()))]
                 for task, v in sorted(a["by_task"].items())]
    return [
        "<h2>Answers</h2>",
        f'<p class="muted">From <code>sftgen answer-prompts</code> (set <b>{_e(a["set"])}</b>): the teacher answers '
        "each accepted prompt; code is built with <code>bal</code> (tests compiled, run only with "
        "<code>answers.run_tests</code>); prose is checked by the judge; failures are repaired with the real errors. "
        "<b>verified</b> = code checked by the toolchain, <b>judged</b> = prose checked by the judge. Cost per phase "
        "(answer-prompts, repair-answers, judge-answers) is in the usage table below. Files in "
        "<code>data/answers/</code>.</p>",
        '<div class="grid">' + "".join(
            f'<div class="card"><div class="muted">{_e(k)}</div><div class="kpi">{_e(v)}</div></div>' for k, v in (
                ("Answered", t), ("Pass rate", _pct(ok, t)), ("First-try pass", _pct(a["first_try"], t)),
                ("Repaired", f'{a["repaired"]} ({_pct(a["repaired"], t)})'), ("Failed", st.get("failed", 0)),
                ("Preference pairs", a["pairs"]), ("Eval overlap", a["overlap"]))) + "</div>",
        '<div class="two" style="margin-top:12px">',
        '<div class="card scroll"><h3>By task type</h3>' + _table(["Task", *statuses, "Pass rate"], task_rows,
                                                                  numeric={1, 2, 3, 4}) + "</div>",
        f'<div class="card"><h3>Attempts used</h3>{_bars(a["attempts"])}</div>',
        "</div>",
        '<div class="two" style="margin-top:12px">',
        '<div class="card"><h3>Why attempts failed</h3>' + (_bars(a["reasons"], alt=True) if a["reasons"] else
                                                            '<p class="muted">None.</p>') + "</div>",
        '<div class="card"><h3>Most common compiler errors</h3>' + (_bars(a["errors"], alt=True) if a["errors"] else
                                                                   '<p class="muted">None.</p>') + "</div>",
        "</div>",
        *([f'<h3 style="margin-top:16px">Failed after all repairs ({len(a["failed"])} shown)</h3>',
           '<div class="card scroll">' + _table(["Prompt", "Item", "Task", "Last problem"], [
               [f'p{f["id"]}', _e(f["ref"]), _e(f["task_type"]), f'<span class="err">{_e((f["feedback"] or "")[:300])}'
                "</span>"] for f in a["failed"]]) + "</div>"] if a["failed"] else []),
    ]


def _eval_html(d: ReportData) -> list[str]:
    e = d.eval_set
    if not e:
        return ["<h2>Eval set</h2>",
                '<div class="card"><p class="muted">Not built yet: run <code>sftgen build-eval</code>.</p></div>']
    modes = ["run", "build", "none"]
    statuses = sorted({k for v in e["verify"].values() for k in v})
    rows = [[_e(m), *[str(e["verify"].get(m, {}).get(st, 0)) for st in statuses],
             str(sum(e["verify"].get(m, {}).values()))] for m in modes if m in e["verify"]]
    o = e["overlap"]
    exports = [[_e(cmd), str(v.get("eval_overlap_dropped", "—")), str(v.get("eval_overlap_in_export", "—"))]
               for cmd, v in e["exports"].items()]
    return [
        "<h2>Eval set</h2>",
        f'<p class="muted">From <code>sftgen build-eval</code>: version {_e(e["version"])}, Ballerina by Example at '
        f"commit <code>{_e((e['commit'] or '')[:12])}</code>, split 30% eval / 70% train by a hash of the example "
        "name. Eval items are checked with the pinned toolchain: <b>run</b> = <code>bal run</code> output equals the "
        "<code>.out</code> transcript, <b>build</b> = every .bal file compiles, <b>none</b> = not checked upstream. "
        "Files in <code>data/eval/</code>.</p>",
        '<div class="grid">' + "".join(
            f'<div class="card"><div class="muted">{_e(k)}</div><div class="kpi">{_e(v)}</div></div>' for k, v in (
                ("Eval items", e["items"]), ("Tagged node#item", f'{e["with_covers"]} ({e["refs"]} refs)'),
                ("Fingerprints", e["fingerprints"]), ("Chunks held out", o["chunks_overlap"]),
                ("Questions held out", o["questions_overlap"]), ("Repo files held out", o["repo_files_overlap"]))
        ) + "</div>",
        '<div class="two" style="margin-top:12px">',
        '<div class="card scroll"><h3>Checks</h3>' + _table(["Mode", *statuses, "Total"], rows,
                                                           numeric=set(range(1, len(statuses) + 2))) + "</div>",
        f'<div class="card"><h3>Items by category</h3>{_bars(e["by_category"])}</div>',
        "</div>",
        '<div class="two" style="margin-top:12px">',
        f'<div class="card"><h3>Held-out chunks by source</h3>{_bars(e["overlap_by_source"], SOURCE_LABELS, alt=True)}'
        '<p class="muted">Chunks of eval pages, plus chunks elsewhere that copy eval code. No questions are '
        "generated from them.</p></div>",
        '<div class="card"><h3>Exports</h3>' + (_table(["Export", "Rows dropped (overlap)", "Overlap in file"],
                                                        exports, numeric={1, 2}) if exports else
                                                 '<p class="muted">No export since the eval set was built.</p>')
        + '<p class="muted">"Overlap in file" re-checks the written rows against the fingerprints; it should be '
        "0.</p></div>",
        "</div>",
        *([f'<h3 style="margin-top:16px">Checks that did not pass ({len(e["problems"])} shown)</h3>',
           '<div class="card scroll">' + _table(["Item", "Mode", "Status", "Detail"], [
               [_e(p["id"]), _e(p["verify_mode"]), _e(p["verify_status"] or "not checked"),
                f'<span class="err">{_e(p["verify_detail"])}</span>'] for p in e["problems"]]) + "</div>"]
          if e["problems"] else []),
    ]


def render_html(d: ReportData, history: list[dict[str, Any]] | None = None, current: str | None = None) -> str:
    """The whole page: the report picker (when there is history) and the report content."""
    from sftgen import report_history as hist

    picker = hist.picker_html(history or [], current)
    return "\n".join([
        "<!doctype html><html lang=en><head><meta charset=utf-8>",
        '<meta name=viewport content="width=device-width,initial-scale=1">',
        f"<title>Pipeline report</title><style>{CSS}{hist.PICKER_CSS if picker else ''}</style></head><body><main>",
        picker, f'<div id="report">{render_body(d)}</div>',
        f"<script>{hist.PICKER_JS}</script>" if picker else "",
        "</main></body></html>",
    ])


def render_body(d: ReportData) -> str:
    """The report content (everything inside <main>); also what is saved per run."""
    srcs = [x for x in d.sources if x in d.pages or x in d.chunks] + sorted(
        (set(d.pages) | set(d.chunks)) - set(d.sources))
    statuses = sorted({st for v in d.pages.values() for st in v})
    page_rows = [[_e(SOURCE_LABELS.get(src, src)), *[str(d.pages.get(src, {}).get(st, 0)) for st in statuses],
                  str(sum(d.pages.get(src, {}).values()))] for src in srcs]
    chunk_by_source = {SOURCE_LABELS.get(src, src): sum(n for k, n in d.chunks.get(src, {}).items() if k != "stale")
                       for src in srcs if src in d.chunks}
    failed = sum(v.get("failed", 0) + v.get("blocked", 0) for v in d.pages.values())
    qs = d.question_status
    answered = qs.get("answered", 0)
    cost_total = sum(u["cost_usd"] or 0 for u in d.usage)

    kpis = [("Pages", d.total_pages), ("Failed pages", failed), ("Chunks", sum(chunk_by_source.values())),
            ("Questions", d.total_questions), ("Answered", answered), ("Pending", qs.get("pending", 0)),
            ("Failed answers", qs.get("failed", 0)), ("LLM cost", f"${cost_total:.4f}")]
    parts = [
        "<h1>Ballerina Q&amp;A dataset: pipeline report</h1>",
        f'<p class="muted">Generated {_e(d.generated_at)} from data/pipeline.db · current limits: '
        + _e(", ".join(f"{k}={v}" for k, v in d.limits.items())) + "</p>",
        '<div class="grid">' + "".join(f'<div class="card"><div class="muted">{_e(k)}</div><div class="kpi">{_e(v)}'
                                       "</div></div>" for k, v in kpis) + "</div>",
        *_this_run_html(d),
        "<h2>Pages scraped</h2>",
        '<div class="card">' + _table(["Source", *statuses, "Total"], page_rows,
                                      numeric=set(range(1, len(statuses) + 2))) + "</div>",
        '<p class="muted">chunked = converted and chunked · empty = no usable content · duplicate = same content '
        "as another page · blocked = disallowed by robots.txt · failed = fetch or conversion error</p>",
        f"<h2>Failed pages ({len(d.failed_pages)})</h2>",
        '<div class="card">' + (_table(["Source", "URL", "Status", "Error", "When"], [
            [_e(f["source"]), f'<span class="url">{_e(f["url"])}</span>', _e(f["status"]),
             f'<span class="err">{_e(f["error"])}</span>', _e(f["fetched_at"])] for f in d.failed_pages])
            if d.failed_pages else '<p class="muted">None.</p>') + "</div>",
        *_coverage_html(d),
        *_repos_html(d),
        *_eval_html(d),
        *_prompts_html(d),
        *_answers_html(d),
        *_codebases_html(d),
        *_baselines_html(d),
        *_corpus_html(d),
        *_dataset_html(d),
        "<h2>Chunks per source</h2>",
        f'<div class="card">{_bars(chunk_by_source)}</div>',
        "<h2>Questions</h2>",
        '<div class="two">',
        f'<div class="card"><h3>By source</h3>{_bars(d.questions_by_source, SOURCE_LABELS)}</div>',
        f'<div class="card"><h3>By category</h3>{_bars(d.questions_by_category)}</div>',
        f'<div class="card"><h3>By difficulty</h3>{_bars(d.questions_by_difficulty)}</div>',
        f'<div class="card"><h3>Answer status</h3>{_bars(d.question_status, alt=True)}</div>',
        "</div>",
        "<h2>Validation</h2>",
        f'<div class="card">{_bars(d.answer_status, alt=True)}'
        '<p class="muted">valid = all Ballerina code compiled · invalid = a block failed to compile · '
        "not_checked = no code, bal not installed, or validate not run yet</p></div>",
        "<h2>Token usage and cost per phase</h2>",
        '<div class="card">' + (_table(["Phase", "Models", "Calls", "Cached", "Errors", "Prompt tokens",
                                         "Completion tokens", "Cost (USD)"], [
            [_e(u["phase"]), _e(u["models"]), str(u["calls"]), str(u["cached"] or 0), str(u["errors"] or 0),
             f'{u["prompt_tokens"] or 0:,}', f'{u["completion_tokens"] or 0:,}',
             (f'{u["cost_usd"]:.4f}' if u["cost_usd"] is not None else "n/a")
             + (f' <span class="muted">({u["unpriced"]} calls without a price)</span>' if u["unpriced"] else "")]
            for u in d.usage], numeric={2, 3, 4, 5, 6, 7}) if d.usage else '<p class="muted">No model calls yet.</p>')
        + "</div>",
        "<h2>Run history</h2>",
        '<div class="card">' + _table(["#", "Command", "Status", "Started (UTC)", "Duration", "Limits", "Processed"], [
            [str(r["id"]), _e(r["command"]), _e(r["status"]) + (f'<div class="err">{_e(r["error"])}</div>'
                                                                 if r.get("error") else ""),
             _e(r["started_at"]), f'{r["duration_s"]:.1f}s' if r.get("duration_s") is not None else "—",
             _e(", ".join(f"{k}={v}" for k, v in r["limits"].items())), _e(_fmt_stats(r["stats"]))]
            for r in d.runs], numeric={0}) + "</div>",
        f"<h2>Sample Q&amp;A ({len(d.samples)} random)</h2>",
    ]
    if not d.samples:
        parts.append('<div class="card"><p class="muted">No answers yet.</p></div>')
    for smp in d.samples:
        parts.append(
            f'<div class="card qa"><h3>{_e(smp["question"])}</h3><p>'
            f'<span class="tag">{_e(SOURCE_LABELS.get(smp["source"], smp["source"]))}</span>'
            f'<span class="tag">{_e(smp["category"])}</span><span class="tag">{_e(smp["difficulty"])}</span>'
            f'<span class="tag">{_e(smp["validation"])}</span></p>{_render_answer(smp["answer"])}'
            f'<p class="muted url">Source: <a href="{_e(smp["source_url"])}">{_e(smp["source_url"])}</a></p></div>')
    return "\n".join(parts)


def write_report(s: Settings, db: Database, *, archive: bool = False, command: str = "report",
                 since_run: int | None = None, exit_code: int = 0) -> tuple[Path, str]:
    """Write reports/report.html. With `archive`, also add the *This run* section (runs with id >
    `since_run`, changes since the previous saved report) and save the content as data (report_history)."""
    from datetime import datetime

    from sftgen import report_history as hist

    data = collect(s, db)
    path = s.report_path
    path.parent.mkdir(parents=True, exist_ok=True)
    current = None
    if archive:
        runs = []
        if since_run is not None:
            for r in db.query("SELECT * FROM runs WHERE id > ? ORDER BY id", (since_run,)):
                runs.append({**dict(r), "limits": json.loads(r["limits"] or "{}"),
                             "stats": json.loads(r["stats"] or "{}")})
        now = hist.metrics(data, s)
        before = hist.previous(s)
        at = datetime.now().astimezone()
        current = hist.next_name(s, command, at)
        data.this_run = {"command": command, "exit_code": exit_code, "runs": runs, "metrics": now,
                         "at": at.isoformat(timespec="seconds"),
                         "delta": hist.delta(now, before["metrics"] if before else None),
                         "previous_at": before["at"] if before else None, "index": hist.compare_page(s),
                         "saved": hist.history_dir(s) / current}
        hist.archive(s, render_body(data), name=current, command=command, exit_code=exit_code, runs=runs,
                     metrics_now=now, now=at, css=CSS)
    path.write_text(render_html(data, hist.load_entries(s), current), encoding="utf-8")
    return path, terminal_summary(data, path)
