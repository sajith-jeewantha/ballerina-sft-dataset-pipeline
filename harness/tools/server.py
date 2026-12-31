"""MCP server (stdio) that gives the harness's agents the dataset tools.

It speaks the few MCP methods One Code uses, over newline-delimited JSON. The existing pipeline
database is opened read-only; the only things written are harness/data/ and compile caches in it.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import sqlite3
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from balpipe_common.config import load_settings  # noqa: E402
from balpipe_common.ids import sha256_text  # noqa: E402
from ballerinascraper.collectors.http import PoliteSession  # noqa: E402
from sftgen.clean.extractors import extract_html, extract_learn  # noqa: E402
from sftgen.plan.pool import Entry, load_pool  # noqa: E402
from sftgen.retrieval import fts  # noqa: E402
from sftgen.validate.bal_compiler import BalCompiler  # noqa: E402

from checker import Checker  # noqa: E402
from store import LEVELS, PROJECT_TASKS, TASKS, Refused, Store, leaks, stage  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "harness"
MAX_TEXT = 24_000


class ReadOnlyDb:
    """The pipeline database, with the two methods full-text search needs."""

    def __init__(self, path: Path) -> None:
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.lock = threading.Lock()

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.con.execute(sql, params).fetchall()


class Tools:
    def __init__(self) -> None:
        settings = load_settings(root=ROOT)
        config = json.loads((HARNESS / "config.json").read_text(encoding="utf-8"))
        data = Path(os.environ.get("DATASET_DATA_DIR") or HARNESS / "data")
        state = Path(os.environ.get("DATASET_STATE_DIR") or HARNESS / ".state")
        compiler = BalCompiler(settings.validate_, data / "cache")
        self.checker = Checker(compiler, settings.answers.code_tasks, ROOT, data, [ROOT / ".env", state / "agent" / "auth.json"])
        self.out, self.settings, self.pool_lock = data, settings, threading.Lock()
        self.docs = ReadOnlyDb(ROOT / "data" / "pipeline.db")
        self.web = PoliteSession("dataset-harness/0.1", delay_s=1.0, timeout_s=30, retries=2)
        self.web_lock = threading.Lock()
        self.store = Store(ROOT, data / "harness.db", state / "ledger.jsonl", os.environ.get("DATASET_SESSION", ""),
                           self.checker.check, compiler.version, config["limits"]["max_answer_attempts"], config["models"], self.chunk_url)

    def chunk_url(self, chunk_id: int) -> str | None:
        rows = self.docs.query("SELECT source_url FROM chunks WHERE id = ?", (chunk_id,))
        return rows[0]["source_url"] if rows else None

    # -- finding work ------------------------------------------------------ #
    def list_topics(self, search: str = "", priority: str = "", only_gaps: bool = True, limit: int = 30) -> Any:
        ready, out = self.store.ready_topics(), []
        for n in self.store.nodes.values():
            refs = [f"{n['id']}#{i['id']}" for i in n["must_cover"]]
            done = sum(1 for r in refs if self.store.answered[r] or ready[r])
            if priority and n["priority"] != priority or only_gaps and done == len(refs):
                continue
            if search and search.lower() not in f"{n['id']} {n['title']} {n['summary']}".lower():
                continue
            out.append({"id": n["id"], "title": n["title"], "priority": n["priority"], "items": len(refs), "covered": done})
        order = {"core": 0, "important": 1, "long_tail": 2}
        out.sort(key=lambda t: (order.get(t["priority"], 3), t["covered"] / max(1, t["items"]), t["id"]))
        return {"found": len(out), "topics": out[:max(1, min(limit, 100))]}

    def get_topic(self, node: str) -> Any:
        n, ready = self.store.node(node), self.store.ready_topics()
        items = [{**i, "ref": f"{node}#{i['id']}", "existing_answers": self.store.answered[f"{node}#{i['id']}"],
                  "ready_here": ready[f"{node}#{i['id']}"]} for i in n["must_cover"]]
        return {"id": node, "title": n["title"], "summary": n["summary"], "priority": n["priority"], "modules": n["modules"],
                "items": items, "out_of_scope": n["out_of_scope"], "sources": n["sources"], "related": n["edges"]}

    def search_docs(self, query: str, limit: int = 5) -> Any:
        rows = fts.search(self.docs, query, max(1, min(limit, 10)))
        return [{"chunk": f"chunk:{r['id']}", "url": r["source_url"], "heading": r["heading_path"], "text": r["text"][:6000]} for r in rows]

    @cached_property
    def pool(self) -> list[Entry]:
        """The catalogue's projects that may be used: a known open licence, no copies, and an import that a topic covers."""
        with self.pool_lock:
            found = load_pool(self.settings, self.store.nodes, self.store.edges, set(self.store.nodes))
        return found.entries if found else []

    def tasks_for(self, entry: Entry, node: str) -> list[str]:
        if entry.outdated:
            return ["upgrade"] if not node or node in entry.uses else []
        tasks = ["add_feature"] if node in entry.lacks else ["extend", "explain"] if node in entry.uses or not node else []
        return tasks + (["add_tests"] if not entry.has_tests and (node == "lib.test" or tasks) else [])

    def find_projects(self, node: str = "", search: str = "", task: str = "", limit: int = 10) -> Any:
        """Projects for a topic, unused and easy to read ones first."""
        if node:
            self.store.node(node)
        used, found = self.store.projects_used(), []
        taken = {entry for entry, _, _ in used}
        for e in self.pool:
            tasks = [t for t in self.tasks_for(e, node) if (e.id, node, t) not in used and (not task or t == task)]
            if tasks and (not search or search.lower() in f"{e.id} {' '.join(e.imports)} {e.repo.get('description') or ''}".lower()):
                files = (e.data.get("content") or {}).get("bal_files") or 0
                found.append((e.id in taken, not 2 <= files <= 30, sha256_text(e.id), {
                    "project": e.id, "url": e.data["url"], "about": (e.repo.get("description") or "")[:200], "imports": e.imports[:12],
                    "ballerina": e.data["ballerina_version"], "bal_files": files, "has_tests": e.has_tests, "licence": e.licence, "tasks": tasks}))
        found.sort(key=lambda f: f[:3])
        return {"found": len(found), "projects": [f[3] for f in found[:max(1, min(limit, 40))]]}

    def codebase(self, project: str, task: str) -> dict[str, Any]:
        """A project's record as the published prompts have it."""
        entry = next((e for e in self.pool if e.id == project), None)
        if not entry:
            raise Refused(f"There is no usable project {project}. Take the project value from find_projects.")
        d = entry.pointer()
        return {**{k: d[k] for k in ("repo", "path", "ref", "url", "licence", "ballerina_version", "category")}, "task": task, "entry_id": entry.id}

    def fetch_source(self, url: str) -> Any:
        """Download a page and keep a dated copy, so an answer can be traced to what the page said."""
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise Refused("Only https web pages can be fetched.")
        public_host(parts.hostname)
        with self.web_lock:
            page = self.web.get(url)
        public_host(urlsplit(page.url).hostname or "")
        body = page.text or ""
        got = (extract_learn(body, url) if parts.hostname == "ballerina.io" else None) or \
              (extract_html(body, url) if "html" in (page.content_type or "") else None)
        text = got.markdown if got else body
        licence = self.licence_of(parts)
        source = self.store.add_source(page.url, got.title if got else None, licence, text)
        return {"source": f"source:{source}", "url": page.url, "licence": licence, "length": len(text),
                "text": text[:MAX_TEXT], "cut": len(text) > MAX_TEXT}

    @staticmethod
    def licence_of(parts: Any) -> str:
        """The repository's licence from the register, or 'unknown': never a guess."""
        path = [p for p in parts.path.split("/") if p]
        if parts.hostname in ("github.com", "raw.githubusercontent.com") and len(path) >= 2:
            from balpipe_common.licences import LicenceRegister
            row = LicenceRegister(ROOT / "docs" / "licence-register.csv").get(f"{path[0]}/{path[1]}")
            return (row or {}).get("spdx") or "unknown"
        return "unknown"

    # -- making pairs ------------------------------------------------------ #
    def list_waiting(self, node: str = "") -> Any:
        """Existing prompts without an answer: all topics, or one topic with its next prompts."""
        if not node:
            topics = [p.name.removesuffix(".input.jsonl") for p in sorted((ROOT / "data" / "answers").glob("*.input.jsonl"))]
            return {"topics": {t: n for t in topics if (n := len(self.store.waiting(t)) + len(self.store.unfinished(t)))}}
        rows = self.store.waiting(node)
        return {"node": node, "waiting": len(rows), "about_projects": sum(bool(r["codebase"]) for r in rows),
                "unfinished": [r["record_id"] for r in self.store.unfinished(node)],
                "next": [{"id": r["id"], "task_type": r["task_type"], "prompt": r["prompt"][:120],
                          "project": r["codebase"] and r["codebase"]["url"]} for r in rows[:20]]}

    def load_prompts(self, node: str, count: int = 5, ids: list[str] | None = None) -> Any:
        found = [self.store.item(i) for i in self.store.load(node, max(1, min(count, 50)), ids or [])]
        return {"prompts": [{"prompt_id": r["id"], "id": r["record_id"], "stage": stage(r)} for r in found]}

    def project_of(self, row: sqlite3.Row) -> dict[str, Any] | None:
        if not row["codebase"]:
            return None
        codebase = json.loads(row["codebase"])
        project = {**self.checker.project(codebase), "task": codebase["task"]}
        self.store.set_project(row["id"], project["commit"], unusable(project, codebase["task"]))
        return project

    def get_project(self, prompt_id: int = 0, project: str = "") -> Any:
        """A GitHub project, as a read-only copy on this computer: the one a prompt is about, or one from find_projects."""
        if project:
            codebase = self.codebase(project, "")
            task = "upgrade" if codebase["category"] == "complete_outdated" else ""
            project = {**self.checker.project(codebase), "task": task}
        else:
            project = self.project_of(self.store.item(prompt_id))
        if not project:
            raise Refused(f"Prompt {prompt_id} is not about a GitHub project.")
        if error := unusable(project, project["task"]):
            return {"stage": "blocked", "reason": f"Don't use this project. {error}"}
        folder = Path(project["folder"])
        files = sorted(str(p.relative_to(folder)) for p in Path(project["package"]).rglob("*") if p.is_file())
        return {"folder": str(folder), "package": project["package"], "commit": project["commit"], "files": files[:300],
                **({"build_errors": project["error"]} if project["error"] else {})}

    def run_code(self, code: str) -> Any:
        if problem := leaks(code):
            raise Refused(problem)
        return self.checker.run(code)

    def check_answer(self, answer: str, task_type: str, prompt_id: int = 0) -> Any:
        if task_type not in TASKS:
            raise Refused(f"task_type must be one of {', '.join(TASKS)}.")
        r = self.store.check(answer, task_type, self.project_of(self.store.item(prompt_id)) if prompt_id else None)
        return {"status": r.status, "problems": r.feedback(8) if r.status == "fail" else "", "code_blocks": r.blocks,
                "tests_ran": r.status == "pass" and r.verification == "test"}

    def save_prompt(self, node: str, covers: list[str], task_type: str, difficulty: str, prompt: str, sources: list[str],
                    project: str = "", project_task: str = "") -> Any:
        if not project:
            return self.store.add_prompt(node, covers, task_type, difficulty, prompt, sources)
        if project_task not in PROJECT_TASKS:
            raise Refused(f"project_task must be one of {', '.join(PROJECT_TASKS)}.")
        codebase = self.codebase(project, project_task)
        if (codebase["category"] == "complete_outdated") != (project_task == "upgrade"):
            raise Refused("Use the task upgrade for a project on an old Ballerina version, and the other tasks for current projects.")
        ready = self.checker.project(codebase)
        if error := unusable(ready, project_task):
            raise Refused(f"This project can't be used, so choose another one. {error}")
        return self.store.add_prompt(node, covers, task_type, difficulty, prompt, sources, codebase, ready["commit"])

    def save_answer(self, prompt_id: int, answer: str, context_files: list[str] | None = None) -> Any:
        project = self.project_of(self.store.item(prompt_id))
        read = list(dict.fromkeys(context_files or []))
        if project:
            missing = [f for f in read if ".." in f.split("/") or not (Path(project["folder"]) / f).is_file()]
            if missing or not read:
                raise Refused("context_files must list the project files you read, with paths as get_project gives them. "
                              f"Not found: {', '.join(missing) or 'the list is empty'}.")
        return self.store.add_answer(prompt_id, answer, project, read if project else [])

    def save_review(self, prompt_id: int, claims: list[dict[str, str]]) -> Any:
        return self.store.add_review(prompt_id, claims)

    def get_item(self, prompt_id: int) -> Any:
        r = self.store.item(prompt_id)
        record = json.loads(r["record"] or "{}")
        extra = {"id": record["id"], "checklist": [c["text"] for c in record["checklist"]]} if record else {}
        if r["codebase"]:
            extra |= {"project": json.loads(r["codebase"]), "blocked": r["blocked"]}
        return {"prompt_id": r["id"], **extra, "stage": stage(r), "node": r["node"], "covers": json.loads(r["covers"]),
                "task_type": r["task_type"], "difficulty": r["difficulty"], "prompt": r["prompt"], "sources": json.loads(r["sources"]),
                "answer": r["answer"], "attempt": r["attempt"], "problems": r["problems"], "review_claims": json.loads(r["claims"] or "[]")}

    def status(self, node: str = "") -> Any:
        rows = self.store.all_items(node or None)
        stages: dict[str, list[int]] = {}
        for r in rows:
            stages.setdefault(stage(r), []).append(r["id"])
        given_up = [r["id"] for r in rows if stage(r) == "needs_repair" and r["attempt"] >= self.store.max_attempts]
        return {"prompts": len(rows), "by_stage": {k: {"count": len(v), "prompt_ids": v[:500]} for k, v in stages.items()},
                "out_of_attempts": given_up, "topics_ready": sorted({c for r in rows if stage(r) == "ready" for c in json.loads(r["covers"])}),
                "spending": self.store.spending()}

    def export_dataset(self) -> Any:
        return self.store.export(self.out / "exports")

    def save_to_hf(self) -> Any:
        return self.store.save_to_hf(ROOT / "data" / "hf")


def unusable(project: dict[str, Any], task: str) -> str:
    """Why a project can't be used, or an empty text. An old project may fail to build: the upgrade is there to fix that."""
    return "" if task == "upgrade" and project["found"] else project["error"]


def public_host(host: str) -> None:
    """Refuses addresses inside the user's machine or network."""
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, 443)}
    except OSError:
        raise Refused(f"The site {host} could not be found.") from None
    if not all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses):
        raise Refused(f"{host} is not a public website.")


TEXT, INT = {"type": "string"}, {"type": "integer"}
SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "list_topics": ("List knowledge-graph topics and how many of their items already have answers, biggest core gaps first.",
                    {"search": TEXT, "priority": {**TEXT, "enum": ["core", "important", "long_tail"]}, "only_gaps": {"type": "boolean"}, "limit": INT}, []),
    "get_topic": ("Get one topic: the items to cover, what is out of scope, its sources and related topics.", {"node": TEXT}, ["node"]),
    "search_docs": ("Search the saved Ballerina documentation (spec, by-example, learn pages, library docs). Use this before the web.",
                    {"query": TEXT, "limit": INT}, ["query"]),
    "find_projects": ("Find real GitHub projects in the catalogue for a topic, a task or a search word, with the tasks each one suits. Unused ones first.",
                      {"node": TEXT, "search": {**TEXT, "description": "A module or name, such as ballerinax/kafka"},
                       "task": {**TEXT, "enum": list(PROJECT_TASKS)}, "limit": INT}, []),
    "fetch_source": ("Download a public web page and keep a dated copy. Use it when the saved documentation has no answer.", {"url": TEXT}, ["url"]),
    "list_waiting": ("Existing prompts that have no answer yet: a count per topic, or one topic's next prompts.", {"node": TEXT}, []),
    "load_prompts": ("Load a topic's unfinished and next waiting prompts, or the given ids, so they can be answered. The original files don't change.",
                     {"node": TEXT, "count": INT, "ids": {"type": "array", "items": TEXT, "description": "Original ids, such as lib.test:0044"}}, ["node"]),
    "get_project": ("Get a GitHub project as a read-only copy with its file list: give prompt_id, or a project from find_projects. Also checks that it builds.",
                    {"prompt_id": INT, "project": TEXT}, []),
    "run_code": ("Run a small Ballerina program and get its output. It has no internet and can't change files. Use this instead of the shell.", {"code": TEXT}, ["code"]),
    "check_answer": ("Compile an answer's Ballerina code and run its tests, without saving it. Give prompt_id when the prompt is about a project.",
                     {"answer": TEXT, "task_type": {**TEXT, "enum": list(TASKS)}, "prompt_id": INT}, ["answer", "task_type"]),
    "save_prompt": ("Save a prompt. Refused if it repeats an existing prompt or covers unknown items.",
                    {"node": TEXT, "covers": {"type": "array", "items": TEXT, "description": "Item refs, such as concept.maps#spread_fields"},
                     "task_type": {**TEXT, "enum": list(TASKS)}, "difficulty": {**TEXT, "enum": list(LEVELS)}, "prompt": TEXT,
                     "sources": {"type": "array", "items": TEXT, "description": "URLs, chunk: ids or source: ids that show the answer"},
                     "project": {**TEXT, "description": "Only for a prompt about a project: its value from find_projects"},
                     "project_task": {**TEXT, "enum": list(PROJECT_TASKS)}},
                    ["node", "covers", "task_type", "difficulty", "prompt", "sources"]),
    "save_answer": ("Save an answer. The code is compiled and its tests run here, and the result decides the status.",
                    {"prompt_id": INT, "answer": TEXT, "context_files": {"type": "array", "items": TEXT, "description": "Only for a project: the files you read"}},
                    ["prompt_id", "answer"]),
    "save_review": ("Save a review of an answer you did not write. The verdict is worked out from the claims.",
                    {"prompt_id": INT, "claims": {"type": "array", "items": {"type": "object", "properties": {
                        "claim": TEXT, "verdict": {**TEXT, "enum": ["true", "false", "unproven"]},
                        "evidence": {**TEXT, "description": "The source and what it says, or the program you ran and its output"}},
                        "required": ["claim", "verdict", "evidence"]}}}, ["prompt_id", "claims"]),
    "get_item": ("Get a saved prompt with its last answer, compiler problems and review.", {"prompt_id": INT}, ["prompt_id"]),
    "status": ("Counts by stage, prompts waiting for work, topics finished and money spent.", {"node": TEXT}, []),
    "export_dataset": ("Write every ready pair and its prompt to a new export folder, in the published datasets' formats. Only when the user asks.", {}, []),
    "save_to_hf": ("Add every new ready pair and its prompt to data/hf, next to the published ones. The user is asked first.", {}, []),
}
READ_ONLY = {"list_waiting", "list_topics", "get_topic", "search_docs", "find_projects", "check_answer", "run_code", "get_item", "status"}
SLOW = {"get_project", "save_prompt", "run_code", "check_answer", "save_answer"}   # these may run Ballerina


def tool_list() -> list[dict[str, Any]]:
    return [{"name": name, "description": about, "annotations": {"readOnlyHint": name in READ_ONLY},
             "inputSchema": {"type": "object", "properties": props, "required": required, "additionalProperties": False}}
            for name, (about, props, required) in SPECS.items()]


def call(tools: Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name not in SPECS:
            raise Refused(f"There is no tool {name}.")
        result = getattr(tools, name)(**args)
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}]}
    except Exception as exc:  # the agent gets the reason; the server keeps running
        if not isinstance(exc, (Refused, TypeError)):
            traceback.print_exc(file=sys.stderr)
        return {"content": [{"type": "text", "text": str(exc) or type(exc).__name__}], "isError": True}


def serve() -> None:
    out, out_lock = sys.stdout, threading.Lock()
    sys.stdout = sys.stderr  # nothing but protocol messages may reach the real stdout
    tools = Tools()

    def send(message_id: Any, **body: Any) -> None:
        with out_lock:
            out.write(json.dumps({"jsonrpc": "2.0", "id": message_id, **body}, ensure_ascii=False) + "\n")
            out.flush()

    # Up to 12 agents call at once. Ballerina needs much memory, so only a few of those run together; the rest never wait for them.
    with ThreadPoolExecutor(max_workers=4) as slow, ThreadPoolExecutor(max_workers=8) as fast:
        for line in sys.stdin:
            if not line.strip():
                continue
            msg = json.loads(line)
            method, message_id = msg.get("method"), msg.get("id")
            if message_id is None:
                continue
            if method == "initialize":
                send(message_id, result={"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                                         "serverInfo": {"name": "dataset", "version": "0.1.0"}})
            elif method == "ping":
                send(message_id, result={})
            elif method == "tools/list":
                send(message_id, result={"tools": tool_list()})
            elif method == "tools/call":
                p = msg["params"]
                (slow if p["name"] in SLOW else fast).submit(lambda i=message_id, p=p: send(i, result=call(tools, p["name"], p.get("arguments") or {})))
            else:
                send(message_id, error={"code": -32601, "message": f"Unknown method {method}"})


if __name__ == "__main__":
    serve()
