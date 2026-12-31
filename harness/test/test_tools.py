"""The rules the dataset tools enforce, and the MCP server itself. Real graph and data, temporary output."""

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "harness" / "tools"))

from checker import Checker, download, files_in  # noqa: E402
from server import SPECS, Tools, public_host  # noqa: E402
from store import Refused, Store, sha256_text, stage  # noqa: E402

CALL = {"session": "s1", "status": 200, "model": "deepseek/x", "host": "DeepSeek", "thinking": "medium", "cost_usd": 0.01}
PROMPT = "How do I merge two zebra inventory maps in Ballerina so that the right-hand warehouse always wins?"
TRUE = [{"claim": "Later fields win", "verdict": "true", "evidence": "Ran it: printed {\"a\":2}"}]


@pytest.fixture
def store(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps(CALL) + "\n")
    state = SimpleNamespace(result="pass")
    check = lambda answer, task, project=None: SimpleNamespace(status=state.result, feedback=lambda n: "main.bal:1: broken")  # noqa: E731
    s = Store(ROOT, tmp_path / "h.db", ledger, "s1", check, "2201.14.1", 2, {CALL["model"]: {"dataset": True}, "qwen/chat": {"dataset": False}},
              lambda chunk: {1: "https://ballerina.io/spec/"}.get(chunk))
    s.fake = state
    s.really_author, s.author = s.author, lambda text: json.dumps([{k: CALL[k] for k in ("model", "host", "thinking")}])
    return s


def prompt(s, text=PROMPT, covers=("map_type",), node="concept.maps"):
    return s.add_prompt(node, list(covers), "write_code", "beginner", text, ["chunk:1"])["prompt_id"]


def test_bad_prompts_are_refused(store):
    prompt(store)
    for kwargs, reason in [({}, "Nearly the same"), ({"covers": ["nope"], "text": "x" * 50}, "Unknown"),
                           ({"covers": ["concept.loops#" + "x"], "text": "y" * 50}, "Unknown"),
                           ({"node": "concept.map"}, "Unknown topic"),
                           ({"text": "Why does this fail when I read /Users/someone/app/main.bal in my project?"}, "home folder")]:
        with pytest.raises(Refused, match=reason):
            prompt(store, **kwargs)
    published = json.loads(next((ROOT / "data/hf/ballerina-sft/data").glob("*.jsonl")).open().readline())
    with pytest.raises(Refused, match="Nearly the same"):
        prompt(store, text=published["messages"][0]["content"])


def test_code_decides_the_stage(store):
    pid = prompt(store)
    with pytest.raises(Refused, match="not waiting"):
        store.add_review(pid, TRUE)
    store.fake.result = "fail"
    assert store.add_answer(pid, "a" * 50)["stage"] == "needs_repair"
    store.fake.result = "pass"
    assert store.add_answer(pid, "b" * 50) | {"answer_id": 0} == {
        "answer_id": 0, "attempt": 2, "status": "build_ok", "problems": "", "stage": "needs_review"}
    with pytest.raises(Refused, match="evidence"):
        store.add_review(pid, [{"claim": "x", "verdict": "true", "evidence": "sure"}])
    assert store.add_review(pid, [*TRUE, {**TRUE[0], "verdict": "unproven"}])["stage"] == "needs_repair"
    with pytest.raises(Refused, match="all 2 attempts"):
        store.add_answer(pid, "c" * 50)


def test_only_ready_pairs_are_exported(store, tmp_path):
    store.root = tmp_path
    first, _ = prompt(store), prompt(store, "Explain why a readonly giraffe catalogue map rejects a later assignment, please.")
    with pytest.raises(Refused, match="Nothing is ready"):
        store.export(tmp_path / "out")
    store.add_answer(first, "a" * 50)
    store.add_review(first, TRUE)
    out = store.export(tmp_path / "out")
    assert out["pairs"] == {"concept.maps": 1}
    folder = tmp_path / out["folder"]
    read = lambda kind: [json.loads(x) for x in (folder / kind / "concept.maps.jsonl").read_text().splitlines()]  # noqa: E731
    (pair,), (asked,), (details,) = read("ballerina-sft"), read("ballerina-sft-prompts"), read("details")
    assert pair["id"] == asked["id"] == details["id"] == "concept.maps:h0001"
    assert pair["teacher"] == {"model": "deepseek/x", "thinking": "medium", "harness": "balforge"}
    assert (asked["prompt"], asked["kind"], asked["edge"]) == (PROMPT, "single", None)
    assert asked["grounding_urls"] == ["https://ballerina.io/spec/"]
    assert details["sources"] == ["chunk:1"] and details["attempts"] == details["claims_checked"] == 1


def test_exports_have_the_published_formats(store, tmp_path):
    """Same fields, in the same order and of the same types, as every record already published."""
    graph = store.edges[0]
    linked = [f"{graph['source']}#{store.nodes[graph['source']]['must_cover'][0]['id']}",
              f"{graph['target']}#{store.nodes[graph['target']]['must_cover'][0]['id']}"]
    pids = [prompt(store), prompt(store, "Explain why a readonly giraffe catalogue map rejects a later assignment.", ("map_type", "spread_fields")),
            prompt(store, "Which annotation should describe my penguin feeding schedule record?", linked, graph["source"])]
    for pid in pids:
        store.add_answer(pid, "a" * 50)
        store.add_review(pid, TRUE)
    about = {k: "x" for k in ("repo", "path", "ref", "url", "licence", "ballerina_version", "category")} | {"task": "extend", "entry_id": "gh:x"}
    add = lambda: store.add_prompt("concept.maps", ["map_type"], "write_code", "beginner", "Add a flamingo lookup to our zoo service.", ["chunk:1"], about, "c0")  # noqa: E731
    project = add()["prompt_id"]
    store.add_answer(project, "a" * 50, None, ["main.bal"])
    store.add_review(project, TRUE)
    of_project = store.records(store.item(project))
    assert (of_project[0]["kind"], of_project[1]["context_mode"], of_project[0]["context_files"]) == ("codebase", "codebase", ["main.bal"])
    assert of_project[0]["codebase"] == of_project[1]["codebase"] == about and of_project[1]["edge"] is None
    records = [store.records(store.item(pid)) for pid in pids]
    assert [r[0]["kind"] for r in records] == ["single", "same_node", "linked"]
    assert records[2][1]["edge"] == {k: graph[k] for k in ("source", "rel", "target")}
    shape = lambda v: {k: shape(x) for k, x in v.items()} if isinstance(v, dict) else type(v)  # noqa: E731
    for n, kind in enumerate(("ballerina-sft", "ballerina-sft-prompts")):
        published = [json.loads(x) for f in (ROOT / "data/hf" / kind / "data").glob("*.jsonl") for x in f.open()]
        assert {tuple(p) for p in published} == {tuple(r[n]) for r in [*records, of_project]}
        assert {tuple(p["codebase"]) for p in published if p["codebase"]} == {tuple(about)}
        for field in records[0][n]:
            known = [shape(p[field]) for p in published]
            assert all(shape(r[n][field]) in known for r in records), field
        assert published[0].get("graph_version", published[0].get("prompt_graph_version")) == store.graph_version


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "10.0.0.1", "169.254.169.254"])
def test_private_addresses_are_refused(host):
    with pytest.raises(Refused, match="public"):
        public_host(host)


def test_server_over_stdio(tmp_path):
    (tmp_path / "ledger.jsonl").write_text(json.dumps(CALL) + "\n")
    env = {**os.environ, "DATASET_DATA_DIR": str(tmp_path / "data"), "DATASET_STATE_DIR": str(tmp_path), "DATASET_SESSION": "s1"}
    good = "Use a map:\n```ballerina\nimport ballerina/io;\npublic function main() {\n    map<int> m = {a: 1};\n    io:println(m);\n}\n```"
    calls = [("list_topics", {"priority": "core"}), ("get_topic", {"node": "concept.maps"}), ("search_docs", {"query": "spread field mapping constructor"}),
             ("find_projects", {"search": "ballerinax/kafka", "limit": 2}), ("check_answer", {"answer": good, "task_type": "write_code"}),
             ("check_answer", {"answer": good.replace("map<int>", "map<nope>"), "task_type": "write_code"}),
             ("fetch_source", {"url": "https://127.0.0.1/x"}), ("status", {}), ("nope", {}), ("get_topic", {"wrong": 1})]
    msgs = [{"id": "i", "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, {"method": "notifications/initialized"}, {"id": "l", "method": "tools/list"},
            *({"id": n, "method": "tools/call", "params": {"name": c, "arguments": a}} for n, (c, a) in enumerate(calls))]
    p = subprocess.run([sys.executable, "-u", str(ROOT / "harness/tools/server.py")], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                       capture_output=True, text=True, env=env, timeout=120)
    got = {m["id"]: m["result"] for m in map(json.loads, p.stdout.splitlines())}
    assert {t["name"] for t in got["l"]["tools"]} == set(SPECS) and all(hasattr(Tools, n) for n in SPECS)
    text = lambda n: got[n]["content"][0]["text"]  # noqa: E731
    assert json.loads(text(0))["topics"][0]["priority"] == "core"
    assert len(json.loads(text(1))["items"]) == 13
    assert json.loads(text(2))[0]["chunk"].startswith("chunk:")
    assert len(json.loads(text(3))["projects"]) == 2
    assert json.loads(text(4))["status"] == "pass", text(4)
    assert "nope" in json.loads(text(5))["problems"]
    assert "public" in text(6) and json.loads(text(7))["prompts"] == 0
    assert got[6]["isError"] and got[8]["isError"] and got[9]["isError"]


def test_a_save_needs_a_recorded_author_whose_terms_allow_training(store, monkeypatch):
    monkeypatch.setattr("store.time.sleep", lambda s: None)
    wrote = lambda model, text: {**CALL, "model": model, "saved": [sha256_text(text)]}  # noqa: E731
    store.ledger.write_text("".join(json.dumps(r) + "\n" for r in (
        wrote("deepseek/x", "by the teacher"), wrote("qwen/chat", "by another"),
        wrote("deepseek/x", "copied"), wrote("qwen/chat", "copied"), {**wrote("deepseek/x", "old"), "session": "s0"})))
    assert json.loads(store.really_author("by the teacher"))[0]["model"] == "deepseek/x"
    for text, reason in (("by another", "qwen/chat"), ("copied", "qwen/chat"), ("old", "No recorded"), ("unknown", "No recorded")):
        with pytest.raises(Refused, match=reason):
            store.really_author(text)


# -- existing prompts: loaded, answered with dummy text, exported ---------- #
@pytest.fixture
def waiting(store, tmp_path):
    """Three made-up waiting prompts in a temporary project folder."""
    folder = tmp_path / "data" / "answers"
    folder.mkdir(parents=True)
    rows = [{"id": f"lib.test:000{n}", "prompt": f"Dummy question number {n} for this check", "task_type": "write_code", "difficulty": "beginner",
             "kind": "codebase" if n == 3 else "single", "node": "lib.test", "covers": ["lib.test#" + store.nodes["lib.test"]["must_cover"][0]["id"]],
             "codebase": {"repo": "a/b", "path": "p", "ref": "main"} if n == 3 else None, "grounding_urls": ["https://ballerina.io/"],
             "checklist": [{"id": "x", "text": "y"}]} for n in (1, 2, 3)]
    (folder / "lib.test.input.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    store.root, store.done, store.graph_of = tmp_path, {"lib.test:0001"}, {"lib.test:0002": "old+graph"}
    return store


def test_waiting_prompts_keep_their_records(waiting, tmp_path):
    before = (tmp_path / "data/answers/lib.test.input.jsonl").read_bytes()
    assert [r["id"] for r in waiting.waiting("lib.test")] == ["lib.test:0002", "lib.test:0003"]
    with pytest.raises(Refused, match="lib.test:0001"):
        waiting.load("lib.test", 5, ["lib.test:0001"])
    (pid,) = waiting.load("lib.test", 1, [])
    assert waiting.load("lib.test", 1, []) == [pid]               # unfinished work comes first
    waiting.add_answer(pid, "a" * 50)
    waiting.add_review(pid, TRUE)
    (project,) = waiting.load("lib.test", 5, [])
    waiting.set_project(project, "abc", "broken")
    assert stage(waiting.item(project)) == "blocked"
    with pytest.raises(Refused, match="project can't be used"):
        waiting.add_answer(project, "b" * 50)
    out = waiting.export(tmp_path / "out")
    folder = tmp_path / out["folder"]
    (pair,) = [json.loads(x) for x in (folder / "ballerina-sft" / "lib.test.jsonl").read_text().splitlines()]
    assert (pair["id"], pair["kind"], pair["prompt_graph_version"]) == ("lib.test:0002", "single", "old+graph")
    assert not list((folder / "ballerina-sft-prompts").iterdir())  # those prompts are already published
    assert (tmp_path / "data/answers/lib.test.input.jsonl").read_bytes() == before


def test_real_waiting_prompts_are_found(store):
    rows = store.waiting("lib.test")
    assert rows and not {r["id"] for r in rows} & store.done
    published = [json.loads(x) for x in (ROOT / "data/hf/ballerina-sft/data/lib.test.jsonl").open()]
    assert set(published[0]) - {"messages", "verification", "teacher", "context_files", "prompt_graph_version"} <= set(rows[0])


# -- the code checks: real compiler, real sandbox -------------------------- #
@pytest.fixture(scope="module")
def checker(tmp_path_factory):
    from balpipe_common.config import load_settings
    from sftgen.validate.bal_compiler import BalCompiler
    data = tmp_path_factory.mktemp("data")
    return Checker(BalCompiler(load_settings(root=ROOT).validate_, data / "cache"), ["write_code"], ROOT, data, [ROOT / ".env"])


def answer(test_body, main="function one() returns int => 1;\n", extra=""):
    return (f"**`main.bal`**\n\n```ballerina\n{main}```\n\n**`tests/a_test.bal`**\n\n```ballerina\n{extra}import ballerina/http;\n"
            f"import ballerina/test;\nservice /x on new http:Listener(19457) {{\n    resource function get .() returns int => 1;\n}}\n"
            f"@test:Config {{}}\nfunction check1() returns error? {{\n{test_body}\n}}\n```\n")


def test_paths_come_from_the_line_above():
    files, loose = files_in(answer("") + "```ballerina\n// file: b.bal\nint x = 1;\n```\nText\n```ballerina\nint y = 1;\n```\n")
    assert list(files) == ["main.bal", "tests/a_test.bal", "b.bal"] and loose == ["int y = 1;"]


def test_answer_tests_really_run(checker):
    good = checker.check(answer("""    http:Client local = check new ("http://localhost:19457");
    int got = check local->/x;
    test:assertEquals(got, one(), "the local service answers");"""), "write_code")
    assert (good.status, good.verification) == ("pass", "test"), good.feedback(5)
    bad = checker.check(answer('    test:assertEquals(one(), 2, "one is two");'), "write_code")
    assert bad.reason == "test" and "one is two" in bad.feedback(5)
    unnamed = checker.check("```ballerina\nimport ballerina/test;\n@test:Config {}\nfunction a() {\n    test:assertTrue(true);\n}\n```", "write_code")
    assert unnamed.status == "fail" and "bold" in unnamed.feedback(5)


def test_answer_tests_cannot_leave_the_sandbox(checker, tmp_path):
    outside = tmp_path / "outside.txt"
    r = checker.check(answer(f"""    http:Client web = check new ("https://example.com");
    http:Response|error page = web->/;
    test:assertTrue(page is error || page.statusCode >= 400, "no internet");
    test:assertTrue(file:create("{outside}") is error, "no writing outside");""", extra="import ballerina/file;\n"), "write_code")
    assert r.status == "pass", r.feedback(5)
    assert not outside.exists()
    ran = checker.run(f'import ballerina/file;\nimport ballerina/io;\npublic function main() {{\n    io:println(file:create("{outside}") is error);\n}}')
    assert ran["exit_code"] == 0 and ran["output"].endswith("true") and not outside.exists()


def test_projects_are_checked_on_a_copy(checker, monkeypatch):
    toml = '[package]\norg = "a"\nname = "p"\nversion = "0.1.0"\n[build-options]\ncloud = "docker"\n'
    source = {"b-main/p/Ballerina.toml": toml, "b-main/p/main.bal": "public function two() returns int => 2;\n",
              "b-main/p/tests/old_test.bal": 'import ballerina/test;\n@test:Config {}\nfunction old() {\n    test:assertFail("needs a server");\n}\n',
              "b-main/other/secret.bal": "x", "b-main/p/../../escape.bal": "x"}

    class Page(io.BytesIO):
        status_code = 200

        def iter_content(self, _):
            packed = io.BytesIO()
            with tarfile.open(fileobj=packed, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": "c0ffee"}) as t:
                for name, text in source.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(text)
                    t.addfile(info, io.BytesIO(text.encode()))
            return [packed.getvalue()]

    import requests
    monkeypatch.setattr(requests, "get", lambda url, **k: Page())
    codebase = {"repo": "a/b", "ref": "main", "path": "p"}
    with pytest.raises(Refused, match="not a GitHub project"):
        download({**codebase, "repo": "../x"}, checker.projects / "bad")
    assert "unsafe" in checker.project({**codebase, "repo": "a/bad"})["error"]
    assert not (checker.projects / "escape.bal").exists()
    source.pop("b-main/p/../../escape.bal")
    project = {**checker.project(codebase), "task": "add_tests"}
    assert (project["commit"], project["error"]) == ("c0ffee", "")
    assert not (Path(project["folder"]) / "other").exists()
    new = lambda n: f'**`tests/new_test.bal`**\n\n```ballerina\nimport ballerina/test;\n@test:Config {{}}\nfunction added() {{\n    test:assertEquals(two(), {n}, "two");\n}}\n```'  # noqa: E731
    good = checker.check(new(2), "write_code", project)            # the project's own failing test is not held against it
    assert (good.status, good.verification) == ("pass", "test"), good.feedback(5)
    assert checker.check(new(3), "write_code", project).reason == "test"
    assert not (Path(project["package"]) / "tests/new_test.bal").exists()
    assert checker.check("It adds two numbers.", "explain", {**project, "task": "explain"}).status == "no_code"
    upgrade = {**project, "task": "upgrade"}
    assert "Ballerina.toml" in checker.check(new(2), "fix_code", upgrade).feedback(5)
    moved = new(2) + f'\n\n**`Ballerina.toml`**\n\n```toml\n[package]\norg = "a"\nname = "p"\nversion = "0.1.0"\ndistribution = "{checker.compiler.version}"\n```'
    assert checker.check(moved, "fix_code", upgrade).status == "pass"


def test_ready_pairs_are_added_to_hf_once(waiting, tmp_path):
    hf = tmp_path / "hf"
    old = {}
    for kind in ("ballerina-sft", "ballerina-sft-prompts"):
        lines = (ROOT / "data/hf" / kind / "data/lib.test.jsonl").read_bytes().splitlines()
        old[kind] = b"\n".join(x for x in lines if b'"lib.test:0002"' not in x)                     # and no line end after the last
        (hf / kind / "data").mkdir(parents=True)
        (hf / kind / "data/lib.test.jsonl").write_bytes(old[kind])
    with pytest.raises(Refused, match="no new ready"):
        waiting.save_to_hf(hf)
    (loaded,) = waiting.load("lib.test", 1, [])
    written, unanswered = prompt(waiting), prompt(waiting, "Explain why a readonly giraffe catalogue map rejects a later assignment, please.")
    for pid in (loaded, written):
        waiting.add_answer(pid, "a" * 50)
        waiting.add_review(pid, TRUE)
    out = waiting.save_to_hf(hf)
    assert out["added"] == {"ballerina-sft-prompts": {"concept.maps": 1}, "ballerina-sft": {"lib.test": 1, "concept.maps": 1}}
    assert out["left_out"] == {"needs_answer": 1} and len(out["new_files"]) == 2
    for kind, before in old.items():
        now = (hf / kind / "data/lib.test.jsonl").read_bytes()
        assert now.startswith(before)
        ids = [json.loads(x)["id"] for x in now.splitlines()]
        assert len(ids) == len(set(ids)) == len(before.splitlines()) + (kind == "ballerina-sft")
    with pytest.raises(Refused, match="no new ready"):
        waiting.save_to_hf(hf)
    assert unanswered


def test_projects_suit_the_topic(tmp_path, monkeypatch):
    monkeypatch.setenv("DATASET_DATA_DIR", str(tmp_path))
    tools = Tools()
    by_id = {e.id: e for e in tools.pool}
    found = tools.find_projects(node="lib.sql", limit=40)["projects"]
    assert found and all("lib.sql" in by_id[p["project"]].uses + by_id[p["project"]].lacks and p["licence"] for p in found)
    published = [json.loads(x)["codebase"] for x in (ROOT / "data/hf/ballerina-sft-prompts/data/lib.sql.jsonl").open()]
    real = next(c for c in published if c)
    assert tools.codebase(real["entry_id"], real["task"]) == real
    assert not any((p["project"], "lib.sql", t) in tools.store.used_projects for p in found for t in p["tasks"])
    with pytest.raises(Refused, match="task upgrade"):
        tools.save_prompt("lib.sql", [], "write_code", "beginner", "x", [], next(c for c in by_id if by_id[c].outdated), "extend")


def test_answers_that_use_the_same_port_are_checked_together(checker):
    from concurrent.futures import ThreadPoolExecutor
    both = [answer(f'    test:assertEquals(one(), 1, "answer {n}");') for n in (1, 2)]
    with ThreadPoolExecutor(2) as pool:
        assert [r.status for r in pool.map(lambda a: checker.check(a, "write_code"), both)] == ["pass", "pass"]
