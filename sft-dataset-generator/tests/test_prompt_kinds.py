"""Prompt kinds from the graph's edges and codebase prompts from the pool (docs/prompt_generation.md)."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from balpipe_common.config import ConfigError, KindCfg, Settings
from balpipe_common.db import Database

from sftgen.generate import prompts as gp
from sftgen.generate.llm import Usage
from sftgen.plan.planner import plan, plan_with_pool, summary
from sftgen.plan.pool import load_pool, match_nodes, module_index

NODES = [
    ("lib.http", "library", "core", ["ballerina/http"], ["client_timeout", "client_retry", "service_basics"]),
    ("lib.jwt", "library", "important", ["ballerina/jwt"], ["issue", "validate"]),
    ("lib.mysql", "library", "important", ["ballerinax/mysql"], ["connect", "query"]),
    ("concept.errors", "concept", "core", [], ["check_expr", "fail_stmt"]),
    ("topic.rest", "topic", "core", [], ["crud_api"]),
    ("lib.test", "library", "core", ["ballerina/test"], ["test_function", "assert_equality"]),
    ("tool.dependencies_toml", "tool", "important", [], ["distribution_upgrade"]),
]
EDGES = [
    {"source": "lib.http", "target": "concept.errors", "rel": "uses", "via": ["client_retry"],
     "target_items": ["check_expr"]},
    {"source": "lib.http", "target": "lib.jwt", "rel": "uses", "via": ["service_basics"], "target_items": []},
    {"source": "lib.jwt", "target": "lib.http", "rel": "requires", "via": [], "target_items": []},
    {"source": "lib.jwt", "target": "lib.mysql", "rel": "alternative_to", "via": [], "target_items": []},
    {"source": "topic.rest", "target": "lib.http", "rel": "uses", "via": [], "target_items": []},
    {"source": "topic.rest", "target": "lib.mysql", "rel": "uses", "via": [], "target_items": []},
]


def _entry(eid: str, repo: str, *, category: str = "complete_current", direct: list[str] | None = None,
           kind: str = "package", tests: bool = True, dup: str | None = None, version: str = "2201.12.0",
           path: str = "") -> dict[str, Any]:
    e = {"id": eid, "entry_kind": kind, "name": eid.rsplit(":", 1)[-1], "repo": repo, "path": path,
         "url": f"https://github.com/{repo}", "ref": "main", "category": category, "ballerina_version": version,
         "package": {"org": "acme", "name": eid.rsplit(":", 1)[-1], "license": None},
         "dependencies": {"direct": direct or [], "packages": direct or []},
         "content": {"bal_files": 4, "loc": 300, "has_tests": tests}, "sources": ["github"],
         "confidence": "high", "category_reasons": [], "signals": {}}
    if dup:
        e["duplicate_of"] = dup
    return e


def _seed(root: Path, db: Database) -> None:
    nodes = [{"id": nid, "type": t, "title": nid.split(".")[-1].title(), "summary": f"{nid} summary",
              "priority": prio, "status": "draft", "modules": mods, "out_of_scope": [],
              "must_cover": [], "sources": [], "edges": []} for nid, t, prio, mods, _ in NODES]
    (root / "graph").mkdir(exist_ok=True)
    (root / "graph" / "graph.json").write_text(json.dumps({"schema_version": "0.2", "nodes": nodes, "edges": EDGES}))
    for nid, t, prio, _, items in NODES:
        for it in items:
            db.insert("graph_items", {"ref": f"{nid}#{it}", "node_id": nid, "item_id": it, "node_type": t,
                                      "node_title": nid, "priority": prio, "text": f"Use {it} of {nid}",
                                      "difficulty": json.dumps(["intermediate"]), "own_sources": 0,
                                      "graph_version": "g", "status": "grounded"})
    repos = [{"full_name": "acme/shop", "description": "Online shop backend", "license_spdx": "Apache-2.0",
              "topics": ["ballerina"]},
             {"full_name": "acme/old", "description": "Legacy orders", "license_spdx": "MIT", "topics": []},
             {"full_name": "acme/nolic", "description": "", "license_spdx": None, "topics": []},
             {"full_name": "acme/gpl", "description": "", "license_spdx": "GPL-3.0", "topics": []},
             {"full_name": "acme/mono", "description": "Many connectors", "license_spdx": "Apache-2.0",
              "topics": []}]
    entries = [
        _entry("gh:acme/shop", "acme/shop", direct=["ballerina/http", "ballerinax/mysql.driver", "ballerina/io"],
               tests=False),
        _entry("gh:acme/old", "acme/old", category="complete_outdated", direct=["ballerina/http"],
               version="2201.3.0"),
        _entry("gh:acme/nolic", "acme/nolic", direct=["ballerina/http"]),
        _entry("gh:acme/gpl", "acme/gpl", direct=["ballerina/http"]),
        _entry("gh:acme/shop:copy", "acme/shop", direct=["ballerina/http"], dup="gh:acme/shop", path="copy"),
        _entry("gh:acme/legacy", "acme/old", category="legacy", direct=["ballerina/http"]),
        _entry("bbe:hello", "ballerina-platform/ballerina-distribution", kind="bbe", direct=["ballerina/http"]),
        _entry("gh:acme/shop:tools", "acme/shop", direct=["ballerina/uuid"], path="tools"),
        *[_entry(f"gh:acme/mono:c{i}", "acme/mono", direct=["ballerina/jwt"], path=f"c{i}") for i in range(4)],
    ]
    (root / "codebase").mkdir(exist_ok=True)
    (root / "codebase" / "codebase_pool.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
    (root / "codebase" / "codebase_repos.jsonl").write_text("".join(json.dumps(r) + "\n" for r in repos))
    (root / "codebase" / "codebase_pool_metadata.json").write_text(json.dumps(
        {"generated_at": "2026-11-27T00:00:00+00:00", "schema_version": "1.1"}))


@pytest.fixture()
def graph(settings: Settings, db: Database):  # noqa: ANN201
    _seed(settings.repo_root, db)
    cfg = settings.prompts.model_copy(update={
        "nodes": [], "budgets": {"core": 2, "important": 1, "long_tail": 1},
        "codebase": settings.prompts.codebase.model_copy(update={"max_per_repo": 2})})
    return settings.model_copy(update={"prompts": cfg}), db


def test_match_nodes_uses_direct_imports_and_sub_modules() -> None:
    nodes = {n[0]: {"modules": n[3]} for n in NODES}
    idx = module_index(nodes, set(nodes))
    assert match_nodes(["ballerinax/mysql.driver", "ballerina/io"], idx) == {"lib.mysql"}
    assert match_nodes(["ballerina/http"], idx) == {"lib.http"}
    assert match_nodes(["ballerina/uuid"], idx) == set()


def test_pool_eligibility_and_nodes(graph) -> None:  # noqa: ANN001
    s, db = graph
    from sftgen.plan.planner import load_graph

    nodes, edges = load_graph(s)
    pool = load_pool(s, nodes, edges, set(nodes))
    assert pool is not None and pool.total == 12
    ids = [e.id for e in pool.entries]
    assert ids == ["gh:acme/mono:c0", "gh:acme/mono:c1", "gh:acme/old", "gh:acme/shop"]
    assert pool.excluded == Counter({"unknown licence": 1, "licence not permissive": 1, "duplicate": 1,
                                     "category legacy": 1, "entry kind bbe": 1, "no direct import in scope": 1,
                                     "over max_per_repo": 2})
    shop = next(e for e in pool.entries if e.id == "gh:acme/shop")
    # uses: imported libraries plus the concepts they use; lacks: libraries one `uses` edge away
    assert shop.uses == ["concept.errors", "lib.http", "lib.mysql"] and shop.lacks == ["lib.jwt"]
    assert shop.licence == "Apache-2.0" and shop.pointer()["repo"] == "acme/shop"
    card = shop.card(12)
    assert "Online shop backend" in card and "ballerinax/mysql.driver" in card and "Tests: none" in card
    old = next(e for e in pool.entries if e.id == "gh:acme/old")
    assert "older than the current Swan Lake release" in old.card(12)

    allow = s.prompts.codebase.model_copy(update={"allow_unknown_licence": True})
    s2 = s.model_copy(update={"prompts": s.prompts.model_copy(update={"codebase": allow})})
    assert "gh:acme/nolic" in [e.id for e in load_pool(s2, nodes, edges, set(nodes)).entries]


def test_graph_kinds(graph) -> None:  # noqa: ANN001
    s, db = graph
    units = plan(s, db)
    by_kind: dict[str, list] = {}
    for u in units:
        by_kind.setdefault(u.kind, []).append(u)
    assert {u.ref for u in by_kind["single"]} == {f"{n}#{i}" for n, *_, items in NODES for i in items}

    same = by_kind["same_node"]
    http = [u for u in same if u.item["node_id"] == "lib.http"]
    assert len(http) == 1 and len(http[0].covers) == 3  # 3 items, size 3: only one distinct combination
    assert all(len(set(u.covers)) == len(u.covers) >= 2 for u in same)

    linked = {u.id: u for u in by_kind["linked"]}
    errs = [u for u in linked.values() if u.edge["target"] == "concept.errors"]
    # the via item on the source side and the target_items on the target side
    assert errs and errs[0].covers == ["lib.http#client_retry", "concept.errors#check_expr"]
    jwt = [u for u in linked.values() if u.edge["target"] == "lib.jwt"][0]
    assert jwt.covers[0] == "lib.http#service_basics" and jwt.covers[1].startswith("lib.jwt#")

    pre = by_kind["prerequisite"]
    assert len(pre) == 1 and pre[0].edge["rel"] == "requires" and len(pre[0].covers) == 2
    comp = by_kind["comparison"]
    assert {c.split("#")[0] for c in comp[0].covers} == {"lib.jwt", "lib.mysql"}
    assert all(t in ("design", "explain") for u in comp for t, _ in u.slots)

    scen = by_kind["scenario"]
    assert scen and scen[0].covers[0] == "topic.rest#crud_api"
    assert {c.split("#")[0] for c in scen[0].covers} == {"topic.rest", "lib.http", "lib.mysql"}
    assert all(len(u.slots) == 1 for k, us in by_kind.items() if k != "single" for u in us)

    out = summary(*plan_with_pool(s, db)[:1], s.prompts)
    assert out["kinds"]["single"]["units"] == len(by_kind["single"]) and out["covered_items"] == 13


def test_codebase_units(graph) -> None:  # noqa: ANN001
    s, db = graph
    units, pool = plan_with_pool(s, db)
    cb = {u.entry.id: u for u in units if u.kind == "codebase"}
    assert set(cb) == {e.id for e in pool.entries}
    old = cb["gh:acme/old"]
    assert old.task in ("upgrade", "explain") and old.context_mode == "codebase"
    if old.task == "upgrade":
        assert old.covers[1] == "tool.dependencies_toml#distribution_upgrade" and old.slots[0][0] == "fix_code"
    shop = cb["gh:acme/shop"]
    assert shop.task in ("extend", "add_feature", "add_tests", "explain")
    ctx = shop.context()
    assert ctx["task"] == shop.task and ctx["entry_id"] == "gh:acme/shop" and ctx["licence"] == "Apache-2.0"
    for e_id in ("gh:acme/mono:c0", "gh:acme/mono:c1"):  # has tests and lacks nothing: no add_tests / add_feature
        assert cb[e_id].task in ("extend", "explain")
    # the two mono projects use one node with two items: the least-planned item goes to the second one
    assert {cb["gh:acme/mono:c0"].ref, cb["gh:acme/mono:c1"].ref} == {"lib.jwt#issue", "lib.jwt#validate"}
    out = summary(units, s.prompts, pool)
    assert out["pool"]["eligible"] == 4 and out["pool"]["planned"] == 4 and out["pool"]["file"]

    # outdated projects only get tasks that don't build on the old version
    s2 = s.model_copy(update={"prompts": s.prompts.model_copy(update={"codebase": s.prompts.codebase.model_copy(
        update={"per_entry": 3, "max_entries": 1})})})
    units2, _ = plan_with_pool(s2, db)
    assert len([u for u in units2 if u.kind == "codebase"]) == 3


def test_unknown_kind_is_an_error(graph) -> None:  # noqa: ANN001
    s, db = graph
    bad = s.model_copy(update={"prompts": s.prompts.model_copy(update={"kinds": {"nope": KindCfg()}})})
    with pytest.raises(ConfigError, match="nope"):
        plan(bad, db)


class KindsClient:
    """Writes one distinct prompt per slot; codebase prompts that invent a file are rejected by the reviewer."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fmt: dict[str, dict[str, Any]] = {}
        self.seen: Counter[str] = Counter()
        self.review_projects: list[str] = []

    async def chat_json(self, model, prompt, schema, **fmt):  # noqa: ANN001, ANN201
        self.calls.append(prompt.id)
        self.fmt[prompt.id] = fmt
        if prompt.id.startswith("prompt_writer"):
            slots = [ln for ln in fmt["slots"].splitlines() if ln.strip()]
            key = f"{fmt['items']}|{fmt.get('project')}"
            rnd = self.seen[key]
            self.seen[key] += 1
            out = []
            for i, line in enumerate(slots, 1):
                words = " ".join(f"w{abs(hash((fmt['items'], fmt.get('project'), i, rnd, j))) % 10**8}" for j in range(10))
                text = f"Please help with {line.split('. ', 1)[1]}: {words}"
                if prompt.id == "prompt_writer_codebase" and rnd == 0 and "upgrade" in fmt["task"]:
                    text = f"In src/orders_service.bal of my project, {words}"
                out.append({"slot": i, "prompt": text})
            return schema.model_validate({"prompts": out}), Usage(model, 100, 50, 0.001)
        reviews = []
        if fmt["project"]:
            self.review_projects.append(fmt["project"])
        for block in fmt["candidates"].split("--- slot ")[1:]:
            slot = int(block.split(" ", 1)[0])
            bad = ".bal of my project" in block
            reviews.append({"slot": slot, "on_item": 4, "answerable": 4, "clear": 2 if bad else 4, "realistic": 4,
                            "task_fit": 4, "verdict": "reject" if bad else "accept",
                            "reason": "invents a file" if bad else ""})
        return schema.model_validate({"reviews": reviews}), Usage(model, 80, 40, 0.0005)


def test_generate_all_kinds_and_outputs(graph) -> None:  # noqa: ANN001
    s, db = graph
    s = s.model_copy(update={"question_gen_model": "qwen/w", "answer_gen_model": "deepseek/r", "limit_generating": 0,
                             "prompts": s.prompts.model_copy(update={"codebase": s.prompts.codebase.model_copy(
                                 update={"outdated_tasks": ["upgrade"]})})})
    gp.prepare(db)
    client = KindsClient()
    with db.run("generate-prompts", s.limits()) as run:
        stats = asyncio.run(gp._generate(s, db, run, client))  # noqa: SLF001
    assert {"prompt_writer", "prompt_writer_multi", "prompt_writer_codebase"} <= set(client.calls)
    multi = client.fmt["prompt_writer_multi"]
    assert multi["items"].count("\n- [") >= 1 and multi["kind_note"]
    cbf = client.fmt["prompt_writer_codebase"]
    assert "Project:" in cbf["project"] and cbf["task_note"] and "Imports:" in cbf["project"]
    # the reviewer sees the project card too
    assert client.review_projects and all("The request is about this project" in x and "Project:" in x
                                          for x in client.review_projects)

    rows = db.query("SELECT * FROM prompts")
    kinds = Counter(r["kind"] for r in rows)
    assert set(kinds) == {"single", "same_node", "linked", "prerequisite", "comparison", "scenario", "codebase"}
    upgrade = [r for r in rows if r["kind"] == "codebase" and json.loads(r["context"])["task"] == "upgrade"]
    assert upgrade and upgrade[0]["status"] == "rejected" and json.loads(upgrade[0]["review"])["clear"] == 2
    cb = db.one("SELECT * FROM prompts WHERE kind = 'codebase' AND status = 'accepted' LIMIT 1")
    assert cb["context_mode"] == "codebase" and json.loads(cb["context"])["repo"].startswith("acme/")
    linked = db.one("SELECT * FROM prompts WHERE kind = 'linked' LIMIT 1")
    assert len(json.loads(linked["covers"])) >= 2 and json.loads(linked["context"])["edge"]["rel"] == "uses"
    assert stats["rejected"] == len(upgrade)

    # gap-fill: only the rejected codebase slot is open, and round 2 fills it
    open_units = [u for u in plan(s, db) if u.missing]
    assert [u.task for u in open_units] == ["upgrade"]
    with db.run("generate-prompts", s.limits()) as run:
        again = asyncio.run(gp._generate(s, db, run, client))  # noqa: SLF001
    assert again["written"] == 1 and again["accepted"] == 1
    assert summary(plan(s, db), s.prompts)["missing"] == 0

    files = gp.write_outputs(s, db)
    accepted = [json.loads(x) for x in (s.data_root / files["accepted"]).read_text().splitlines()]
    assert {a["kind"] for a in accepted} == set(kinds)
    rec = next(a for a in accepted if a["kind"] == "codebase")
    assert rec["context"]["entry_id"] and rec["context"]["ref"] == "main" and "edge" in rec
    rec = next(a for a in accepted if a["kind"] == "linked")
    assert rec["edge"]["rel"] == "uses" and rec["context"] is None and len(rec["covers"]) >= 2
    manifest = json.loads((s.data_root / files["manifest"]).read_text())
    assert manifest["pool"]["generated_at"].startswith("2026-11-27") and manifest["graph"]["sha256"]
    assert manifest["models"] == {"writer": "qwen/w", "reviewer": "deepseek/r"}
    assert manifest["templates"]["reviewer"] == "2" and manifest["by_kind"]["codebase"]["accepted"] == 4
    cov = json.loads((s.data_root / files["coverage"]).read_text())
    assert cov["missing"] == 0 and cov["pool"]["with_accepted"] == 4
    item = next(i for i in cov["items"] if i["ref"] == "lib.http#client_retry")
    assert item["accepted_covers"] >= item["budget"] + 1  # its own prompts plus the linked ones
