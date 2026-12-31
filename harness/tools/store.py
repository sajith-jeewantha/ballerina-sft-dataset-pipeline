"""The harness's own records (harness/data/harness.db): sources, prompts, answers and reviews.

Everything a model claims about its own work is checked or worked out here: the code writes the
status, the model and the host; the agent only supplies the text. Existing prompts and answers
under data/ are read (to avoid repeating them) and never written.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from balpipe_common.ids import sha256_text

TASKS = ("write_code", "use_api", "explain", "fix_code", "design")
# what a prompt about a project asks for, with its task type
PROJECT_TASKS = {"extend": "write_code", "add_feature": "write_code", "add_tests": "write_code", "explain": "explain", "upgrade": "fix_code"}
LEVELS = ("beginner", "intermediate", "advanced")
NEAR_DUPLICATE = 0.8
SECRET_RE = re.compile(
    r"sk-or-v1-[A-Za-z0-9]{10}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{24}|hf_[A-Za-z0-9]{20}|gh[pousr]_[A-Za-z0-9]{20}"
    r"|github_pat_[A-Za-z0-9_]{20}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY|AIza[0-9A-Za-z_-]{30}")
LOCAL_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/")
WORD_RE = re.compile(r"[a-z0-9_]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY, url TEXT NOT NULL, sha256 TEXT NOT NULL, title TEXT, licence TEXT NOT NULL,
    fetched_at TEXT NOT NULL, text TEXT NOT NULL, UNIQUE (url, sha256));
CREATE TABLE IF NOT EXISTS prompts (
    id INTEGER PRIMARY KEY, node TEXT NOT NULL, covers TEXT NOT NULL, task_type TEXT NOT NULL,
    difficulty TEXT NOT NULL, prompt TEXT NOT NULL, prompt_hash TEXT NOT NULL UNIQUE, sources TEXT NOT NULL,
    written_by TEXT NOT NULL, session TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answers (
    id INTEGER PRIMARY KEY, prompt_id INTEGER NOT NULL REFERENCES prompts(id), attempt INTEGER NOT NULL,
    answer TEXT NOT NULL, status TEXT NOT NULL, problems TEXT NOT NULL, bal_version TEXT NOT NULL,
    written_by TEXT NOT NULL, session TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (prompt_id, attempt));
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY, answer_id INTEGER NOT NULL REFERENCES answers(id), verdict TEXT NOT NULL,
    claims TEXT NOT NULL, reviewed_by TEXT NOT NULL, session TEXT NOT NULL, created_at TEXT NOT NULL);
-- prompts loaded from data/answers/, with their original record
CREATE TABLE IF NOT EXISTS loaded (
    prompt_id INTEGER PRIMARY KEY REFERENCES prompts(id), record_id TEXT NOT NULL UNIQUE, record TEXT NOT NULL);
-- the GitHub project a prompt is about, why it can't be used, and the files the answer's writer read
CREATE TABLE IF NOT EXISTS projects (
    prompt_id INTEGER PRIMARY KEY REFERENCES prompts(id), codebase TEXT NOT NULL, project_commit TEXT, blocked TEXT,
    context_files TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS hf_saved (prompt_id INTEGER PRIMARY KEY REFERENCES prompts(id), saved_at TEXT NOT NULL);
"""
# the last answer to a prompt, with its last review
LATEST = """
SELECT p.*, a.id AS answer_id, a.attempt, a.answer, a.status, a.problems, a.bal_version, a.written_by AS answered_by,
       r.verdict, r.claims, r.reviewed_by, l.record_id, l.record, j.codebase, j.blocked, j.project_commit, j.context_files, h.saved_at
FROM prompts p
LEFT JOIN loaded l ON l.prompt_id = p.id
LEFT JOIN projects j ON j.prompt_id = p.id
LEFT JOIN hf_saved h ON h.prompt_id = p.id
LEFT JOIN answers a ON a.id = (SELECT id FROM answers WHERE prompt_id = p.id ORDER BY attempt DESC LIMIT 1)
LEFT JOIN reviews r ON r.id = (SELECT id FROM reviews WHERE answer_id = a.id ORDER BY id DESC LIMIT 1)
"""


class Refused(ValueError):
    """The input breaks a rule; the message tells the agent what to fix."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def words(text: str) -> set[str]:
    return set(WORD_RE.findall(text.lower()))


def leaks(text: str) -> str | None:
    if SECRET_RE.search(text):
        return "The text contains something that looks like an API key or private key. Remove it."
    if LOCAL_PATH_RE.search(text):
        return "The text contains a path from someone's home folder. Use a neutral path."
    return None


def stage(row: Any) -> str:
    """Where a prompt stands, from its last answer and that answer's last review."""
    if row["blocked"]:
        return "blocked"
    if row["answer_id"] is None:
        return "needs_answer"
    if row["status"] == "failed":
        return "needs_repair"
    if row["verdict"] is None:
        return "needs_review"
    return "ready" if row["verdict"] == "correct" else "needs_repair"


def append(path: Path, records: list[dict[str, Any]]) -> int:
    """Adds the records whose id isn't in the file yet, and returns how many. The file is replaced in one step, so a
    crash can't leave half a line."""
    old = path.read_bytes() if path.exists() else b""
    known = {json.loads(x)["id"] for x in old.decode("utf-8").splitlines() if x.strip()}
    lines = [json.dumps(r, ensure_ascii=False) + "\n" for r in records if r["id"] not in known]
    if lines:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = path.with_name(f".{path.name}.new")
        fresh.write_bytes(old + (b"" if not old or old.endswith(b"\n") else b"\n") + "".join(lines).encode("utf-8"))
        os.replace(fresh, path)
    return len(lines)


class Store:
    def __init__(self, root: Path, db_path: Path, ledger: Path, session: str, check: Callable[..., Any],
                 bal_version: str, max_attempts: int, models: dict[str, Any],
                 chunk_url: Callable[[int], str | None]) -> None:
        self.root, self.ledger, self.session, self.models = root, ledger, session, models
        self.check, self.bal_version, self.max_attempts = check, bal_version, max_attempts
        self.chunk_url = chunk_url
        self.lock = threading.RLock()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;" + SCHEMA)
        graph_text = (root / "graph" / "graph.json").read_text(encoding="utf-8")
        graph = json.loads(graph_text)
        self.graph_version = f"{graph['schema_version']}+{sha256_text(graph_text)[:12]}"
        self.edges, self.nodes = graph["edges"], {n["id"]: n for n in graph["nodes"]}
        self.items = {f"{n['id']}#{i['id']}": i for n in self.nodes.values() for i in n["must_cover"]}
        self.published: list[tuple[str, set[str]]] = []   # prompts that exist outside this harness
        self.answered: Counter[str] = Counter()           # topics their answers cover
        self.graph_of: dict[str, str] = {}                # the graph version each published prompt was written for
        self.used_projects: set[tuple[str, str, str]] = set()   # project, topic and task of the published prompts
        self.done: set[str] = set()                       # published prompts that already have an answer, kept or dropped
        for path in (root / "data").glob("prompt-answer*.jsonl"):
            self.done.update(json.loads(x)["id"] for x in path.read_text(encoding="utf-8").splitlines() if x.strip())
        for kind in ("ballerina-sft-prompts", "ballerina-sft"):
            for path in sorted((root / "data" / "hf" / kind / "data").glob("*.jsonl")):
                for line in path.read_text(encoding="utf-8").splitlines():
                    row = json.loads(line)
                    if kind == "ballerina-sft":
                        self.answered.update(set(row["covers"]))
                        self.done.add(row["id"])
                    else:
                        text = row.get("prompt") or row["messages"][0]["content"]
                        self.published.append((row["id"], words(text)))
                        self.graph_of[row["id"]] = row["graph_version"]
                        if row["codebase"]:
                            self.used_projects.add((row["codebase"]["entry_id"], row["node"], row["codebase"]["task"]))

    # -- who did the work -------------------------------------------------- #
    def author(self, text: str) -> str:
        """The model whose own tool call contained this text, from the gateway's ledger. Refused unless its terms allow training."""
        sha = sha256_text(text)
        for _ in range(20):                                    # the gateway writes the row just after the reply ends
            rows = [json.loads(x) for x in self.ledger.read_text(encoding="utf-8").splitlines()] if self.ledger.is_file() else []
            wrote = {(r["model"], r["host"], r.get("thinking") or "default") for r in rows
                     if r["session"] == self.session and sha in r.get("saved", ())}
            if wrote:
                break
            time.sleep(0.1)
        else:
            raise Refused("No recorded model call wrote this text, so its author isn't known. Save from inside Balforge.")
        chat_only = sorted({m for m, _, _ in wrote if not self.models.get(m, {}).get("dataset")})
        if chat_only:
            raise Refused(f"{', '.join(chat_only)} wrote this, and its terms don't allow training other models. "
                          "Dataset work needs the teacher: ask the user to type /build-topic or /answer-prompts.")
        return json.dumps([{"model": m, "host": h, "thinking": t} for m, h, t in sorted(wrote)])

    # -- topics ------------------------------------------------------------ #
    def node(self, node_id: str) -> dict[str, Any]:
        if node_id not in self.nodes:
            close = [n for n in self.nodes if words(node_id.replace(".", " ")) & words(n.replace(".", " "))][:8]
            raise Refused(f"Unknown topic {node_id}. Similar: {', '.join(close) or 'none; use list_topics'}.")
        return self.nodes[node_id]

    def ready_topics(self) -> Counter[str]:
        rows = self.db.execute(LATEST).fetchall()
        return Counter(c for r in rows if stage(r) == "ready" for c in set(json.loads(r["covers"])))

    # -- writes ------------------------------------------------------------ #
    def add_source(self, url: str, title: str | None, licence: str, text: str) -> int:
        with self.lock, self.db:
            sha = sha256_text(text)
            self.db.execute("INSERT OR IGNORE INTO sources (url, sha256, title, licence, fetched_at, text) VALUES (?,?,?,?,?,?)",
                            (url, sha, title, licence, now(), text))
            return self.db.execute("SELECT id FROM sources WHERE url = ? AND sha256 = ?", (url, sha)).fetchone()["id"]

    def add_prompt(self, node: str, covers: list[str], task_type: str, difficulty: str, prompt: str,
                   sources: list[str], codebase: dict[str, Any] | None = None, project_commit: str = "") -> dict[str, Any]:
        self.node(node)
        prompt = prompt.strip()
        covers = list(dict.fromkeys(c if "#" in c else f"{node}#{c}" for c in covers))
        unknown = [c for c in covers if c not in self.items]
        if not covers or unknown:
            raise Refused(f"covers must list items of the graph. Unknown: {', '.join(unknown) or 'the list is empty'}.")
        if not any(c.startswith(f"{node}#") for c in covers):
            raise Refused(f"At least one covered item must belong to {node}.")
        if task_type not in TASKS:
            raise Refused(f"task_type must be one of {', '.join(TASKS)}.")
        if codebase and task_type != PROJECT_TASKS[codebase["task"]]:
            raise Refused(f"task_type must be {PROJECT_TASKS[codebase['task']]} for the project task {codebase['task']}.")
        if difficulty not in LEVELS:
            raise Refused(f"difficulty must be one of {', '.join(LEVELS)}.")
        if len(prompt) < 30:
            raise Refused("The prompt is too short to be a real request.")
        if not sources:
            raise Refused("List the sources (URLs or chunk ids) that show the prompt can be answered.")
        if problem := leaks(prompt):
            raise Refused(problem)
        author, mine = self.author(prompt), words(prompt)
        with self.lock, self.db:
            others = [*self.published, *((f"harness:{r['id']}", words(r["prompt"]))
                                         for r in self.db.execute("SELECT id, prompt FROM prompts"))]
            for other, theirs in others:
                if len(mine & theirs) / max(1, len(mine | theirs)) >= NEAR_DUPLICATE:
                    raise Refused(f"Nearly the same as the existing prompt {other}. Write a different one.")
            if codebase and (codebase["entry_id"], node, codebase["task"]) in self.projects_used():
                raise Refused(f"There is already a prompt with the task {codebase['task']} for this project and topic. Choose another project.")
            cur = self.db.execute(
                "INSERT INTO prompts (node, covers, task_type, difficulty, prompt, prompt_hash, sources, written_by, session, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (node, json.dumps(covers), task_type, difficulty, prompt, sha256_text(prompt), json.dumps(sources),
                 author, self.session, now()))
            if codebase:
                self.db.execute("INSERT INTO projects (prompt_id, codebase, project_commit) VALUES (?,?,?)",
                                (cur.lastrowid, json.dumps(codebase, ensure_ascii=False), project_commit))
        return {"prompt_id": cur.lastrowid, "stage": "needs_answer"}

    def projects_used(self) -> set[tuple[str, str, str]]:
        with self.lock:
            rows = self.db.execute("SELECT p.node, j.codebase FROM projects j JOIN prompts p ON p.id = j.prompt_id").fetchall()
        mine = ((json.loads(r["codebase"]), r["node"]) for r in rows)
        return self.used_projects | {(c["entry_id"], node, c["task"]) for c, node in mine if "entry_id" in c}

    # -- prompts that already exist ---------------------------------------- #
    def waiting(self, node: str) -> list[dict[str, Any]]:
        """Prompts of a topic in data/answers/ that have no answer anywhere and aren't loaded yet."""
        path = self.root / "data" / "answers" / f"{self.node(node)['id']}.input.jsonl"
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.is_file() else []
        with self.lock:
            loaded = {r["record_id"] for r in self.db.execute("SELECT record_id FROM loaded")}
        return [r for r in rows if r["id"] not in self.done and r["id"] not in loaded]

    def unfinished(self, node: str) -> list[sqlite3.Row]:
        """Loaded prompts of a topic that still need work and have attempts left."""
        return [r for r in self.all_items(node) if r["record_id"] and stage(r) not in ("ready", "blocked")
                and not (stage(r) == "needs_repair" and r["attempt"] >= self.max_attempts)]

    def load(self, node: str, count: int, record_ids: list[str]) -> list[int]:
        """Unfinished prompts first, then the next waiting ones. The files they come from are only read."""
        waiting = {r["id"]: r for r in self.waiting(node)}
        started = {r["record_id"]: r["id"] for r in self.unfinished(node)}
        chosen = list(dict.fromkeys(record_ids)) or [*started, *waiting][:count]
        if unknown := [i for i in chosen if i not in waiting and i not in started]:
            raise Refused(f"Not waiting for an answer in {node}: {', '.join(unknown)}.")
        if not chosen:
            raise Refused(f"No prompts of {node} are waiting for an answer.")
        with self.lock, self.db:
            for r in (waiting[i] for i in chosen if i not in started):
                r["graph_version"] = self.graph_of.get(r["id"], self.graph_version)
                cur = self.db.execute(
                    "INSERT INTO prompts (node, covers, task_type, difficulty, prompt, prompt_hash, sources, written_by, session, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (r["node"], json.dumps(r["covers"]), r["task_type"], r["difficulty"], r["prompt"], sha256_text(r["prompt"]),
                     json.dumps(r["grounding_urls"]), "[]", self.session, now()))
                self.db.execute("INSERT INTO loaded (prompt_id, record_id, record) VALUES (?,?,?)",
                                (cur.lastrowid, r["id"], json.dumps(r, ensure_ascii=False)))
                if r["codebase"]:
                    self.db.execute("INSERT INTO projects (prompt_id, codebase) VALUES (?,?)",
                                    (cur.lastrowid, json.dumps(r["codebase"], ensure_ascii=False)))
                started[r["id"]] = cur.lastrowid
        return [started[i] for i in chosen]

    def set_project(self, prompt_id: int, commit: str, error: str) -> None:
        """A project that is gone or doesn't build before any change can't prove an answer, so its prompt is set aside."""
        with self.lock, self.db:
            self.db.execute("UPDATE projects SET project_commit = ?, blocked = ? WHERE prompt_id = ?",
                            (commit, f"The project can't be used. {error}" if error else None, prompt_id))

    def add_answer(self, prompt_id: int, answer: str, project: dict[str, Any] | None = None,
                   context_files: list[str] | None = None) -> dict[str, Any]:
        row = self.item(prompt_id)
        if stage(row) == "blocked":
            raise Refused(f"Prompt {prompt_id} can't be answered. {row['blocked']}")
        answer = answer.strip()
        if stage(row) in ("ready", "needs_review"):
            raise Refused(f"Prompt {prompt_id} is already at '{stage(row)}'; it doesn't need a new answer.")
        attempt = (row["attempt"] or 0) + 1
        if attempt > self.max_attempts:
            raise Refused(f"Prompt {prompt_id} has used all {self.max_attempts} attempts. Leave it for the user.")
        if len(answer) < 40:
            raise Refused("The answer is too short.")
        if problem := leaks(answer):
            raise Refused(problem)
        author = self.author(answer)
        result = self.check(answer, row["task_type"], project)  # slow: outside the lock
        status = {"pass": "build_ok", "no_code": "no_code"}.get(result.status, "failed")
        problems = result.feedback(8) if status == "failed" else ""
        with self.lock, self.db:
            try:
                cur = self.db.execute(
                    "INSERT INTO answers (prompt_id, attempt, answer, status, problems, bal_version, written_by, session, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (prompt_id, attempt, answer, status, problems, self.bal_version, author, self.session, now()))
            except sqlite3.IntegrityError:
                raise Refused(f"Another agent just answered prompt {prompt_id}. Get the item again.") from None
            self.db.execute("UPDATE projects SET context_files = ? WHERE prompt_id = ?", (json.dumps(context_files or []), prompt_id))
        return {"answer_id": cur.lastrowid, "attempt": attempt, "status": status, "problems": problems,
                "stage": "needs_repair" if status == "failed" else "needs_review"}

    def add_review(self, prompt_id: int, claims: list[dict[str, str]]) -> dict[str, Any]:
        """The verdict follows from the checked claims: one wrong or unproven claim is enough for a repair."""
        row = self.item(prompt_id)
        if stage(row) != "needs_review":
            raise Refused(f"Prompt {prompt_id} is at '{stage(row)}', not waiting for a review.")
        if not claims:
            raise Refused("List each factual claim you checked, with its verdict and evidence.")
        for c in claims:
            if c.get("verdict") not in ("true", "false", "unproven"):
                raise Refused("Each claim's verdict must be true, false or unproven.")
            if not str(c.get("claim", "")).strip() or len(str(c.get("evidence", "")).strip()) < 15:
                raise Refused("Each claim needs its text and real evidence: a source with what it says, or a program with its output.")
        verdict = "correct" if all(c["verdict"] == "true" for c in claims) else "needs_repair"
        author = self.author("\n".join("\n".join((c["claim"], c["verdict"], c["evidence"])) for c in claims).strip())
        with self.lock, self.db:
            self.db.execute("INSERT INTO reviews (answer_id, verdict, claims, reviewed_by, session, created_at) VALUES (?,?,?,?,?,?)",
                            (row["answer_id"], verdict, json.dumps(claims), author, self.session, now()))
        return {"verdict": verdict, "stage": "ready" if verdict == "correct" else "needs_repair"}

    # -- reads ------------------------------------------------------------- #
    def item(self, prompt_id: int) -> sqlite3.Row:
        with self.lock:
            row = self.db.execute(f"SELECT * FROM ({LATEST}) WHERE id = ?", (prompt_id,)).fetchone()
        if row is None:
            raise Refused(f"There is no prompt {prompt_id}.")
        return row

    def all_items(self, node: str | None = None) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(f"SELECT * FROM ({LATEST}) WHERE ? IS NULL OR node = ? ORDER BY id", (node, node)).fetchall()

    def spending(self) -> dict[str, float]:
        rows = [json.loads(x) for x in self.ledger.read_text(encoding="utf-8").splitlines()] if self.ledger.is_file() else []
        return {"session_usd": round(sum(r["cost_usd"] for r in rows if r["session"] == self.session), 4),
                "total_usd": round(sum(r["cost_usd"] for r in rows), 4)}

    def save_to_hf(self, hf: Path) -> dict[str, Any]:
        """Adds each ready pair once to the two dataset folders. Lines already there are never changed or removed."""
        with self.lock, self.db:
            rows = self.all_items()
            new = [r for r in rows if stage(r) == "ready" and not r["saved_at"]]
            if not new:
                raise Refused("There are no new ready pairs to save.")
            added: dict[str, dict[str, list[dict[str, Any]]]] = {"ballerina-sft-prompts": {}, "ballerina-sft": {}}
            for r in new:
                pair, prompt, _ = self.records(r)
                added["ballerina-sft"].setdefault(r["node"], []).append(pair)
                if not r["record"]:                             # a loaded prompt is already in the prompts dataset
                    added["ballerina-sft-prompts"].setdefault(r["node"], []).append(prompt)
            new_files = [f"{kind}/data/{node}.jsonl" for kind, nodes in added.items() for node in nodes
                         if not (hf / kind / "data" / f"{node}.jsonl").exists()]
            # Prompts first: if the second write fails, saving again adds what is missing and repeats nothing.
            written = {kind: {node: append(hf / kind / "data" / f"{node}.jsonl", records) for node, records in nodes.items()}
                       for kind, nodes in added.items()}
            self.db.executemany("INSERT INTO hf_saved (prompt_id, saved_at) VALUES (?,?)", [(r["id"], now()) for r in new])
        left = Counter(stage(r) for r in rows if stage(r) != "ready")
        return {"added": written, "new_files": new_files, "left_out": dict(left),
                "note": "The README files of the datasets were not changed, and nothing was uploaded."}

    def export(self, out_dir: Path) -> dict[str, Any]:
        """Ready pairs only, one file per topic, in the formats of the two published datasets, plus details for the user.
        A loaded prompt is already published, so only its answer is written. Never overwrites a run."""
        files: dict[str, dict[str, list[dict[str, Any]]]] = {"ballerina-sft": {}, "ballerina-sft-prompts": {}, "details": {}}
        for r in self.all_items():
            if stage(r) == "ready":
                for kind, record in zip(files, self.records(r)):
                    if kind != "ballerina-sft-prompts" or not r["record"]:
                        files[kind].setdefault(r["node"], []).append(record)
        ready = files["ballerina-sft"]
        if not ready:
            raise Refused("Nothing is ready to export yet.")
        target = out_dir / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        for kind, nodes in files.items():
            (target / kind).mkdir(parents=True, exist_ok=False)
            for node, rows in nodes.items():
                (target / kind / f"{node}.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")
        return {"folder": os.path.relpath(target, self.root), "pairs": {n: len(v) for n, v in ready.items()},
                "upload": ["ballerina-sft", "ballerina-sft-prompts"], "keep_local": ["details"]}

    def records(self, r: sqlite3.Row) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """One ready pair as its answer record, its prompt record and its details. Fields and order: harness/README.md."""
        covers, sources, writers = json.loads(r["covers"]), json.loads(r["sources"]), json.loads(r["answered_by"])
        others = {c.split("#")[0] for c in covers} - {r["node"]}
        codebase = json.loads(r["codebase"]) if r["codebase"] else None
        kind = "codebase" if codebase else "linked" if others else "same_node" if len(covers) > 1 else "single"
        edge = None if codebase else next(({k: e[k] for k in ("source", "rel", "target")} for e in self.edges
                     if r["node"] in (e["source"], e["target"]) and others & {e["source"], e["target"]}), None)
        record_id = f"{r['node']}:h{r['id']:04d}"              # the h keeps it apart from the published ids
        original = json.loads(r["record"] or "{}")             # a loaded prompt keeps its id, kind and graph version
        record_id, kind = original.get("id", record_id), original.get("kind", kind)
        graph_version = original.get("graph_version", self.graph_version)
        task = {"task_type": r["task_type"], "difficulty": r["difficulty"], "kind": kind, "node": r["node"], "covers": covers}
        return ({
            "id": record_id,
            "messages": [{"role": "user", "content": r["prompt"]}, {"role": "assistant", "content": r["answer"]}],
            **task, "codebase": codebase, "context_files": json.loads(r["context_files"] or "[]"),
            # Balforge repairs an answer and never starts a second one, so there is one fresh answer.
            "verification": {"status": r["status"], "bal_version": r["bal_version"], "fresh_answers": 1, "error": None},
            "teacher": {"model": writers[0]["model"], "thinking": writers[0]["thinking"], "harness": "balforge"},
            "prompt_graph_version": graph_version,
        }, {
            "id": record_id, "prompt": r["prompt"], **task, "edge": edge, "context_mode": "codebase" if codebase else "standalone", "codebase": codebase,
            "grounding_urls": list(dict.fromkeys(u for u in map(self.url_of, sources) if u)),
            "unit": f"balforge:{record_id}", "status": "draft", "graph_version": self.graph_version,
        }, {
            "id": record_id, "sources": sources, "attempts": r["attempt"], "claims_checked": len(json.loads(r["claims"])),
            "prompt_models": json.loads(r["written_by"]), "answer_models": writers, "project_commit": r["project_commit"],
        })

    def url_of(self, source: str) -> str | None:
        """The web address behind a source: a URL, a chunk: id of the saved documentation or a source: id of a fetched page."""
        kind, _, number = source.partition(":")
        if kind in ("http", "https"):
            return source
        if not number.isdigit():
            return None
        if kind == "chunk":
            return self.chunk_url(int(number))
        row = self.db.execute("SELECT url FROM sources WHERE id = ?", (int(number),)).fetchone() if kind == "source" else None
        return row["url"] if row else None
