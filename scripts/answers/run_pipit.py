#!/usr/bin/env python3
"""Generate SFT answers with Pipit, one prompt per run.

Each prompt gets a fresh `pipit -p` run with docs/answer_generation_instruction.md
added to the system prompt. The agent writes one record per attempt to
data/answers/<node>/<id>__a<N>.json. A prompt is retried in a fresh run (up to
--max-attempts) only when the last attempt did not end in a final status.
Re-running the script resumes: finished prompts are skipped.

Example:
    python3 scripts/answers/run_pipit.py --from lib.http:0001 --to lib.http:0010 --workers 2
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "docs" / "answer_generation_instruction.md"
REPOS = Path("/tmp/sft-repos")
DEFAULT_PIPIT = f"node {Path.home() / 'projects' / 'pipit' / 'app' / 'bin.mjs'}"

# A record with one of these statuses needs no new attempt.
FINAL = {"build_ok", "no_code", "baseline_broken", "no_repo"}

_repo_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def safe(pid: str) -> str:
    return pid.replace(":", "_")


def attempts_for(out_dir: Path, pid: str) -> tuple[int, str | None]:
    """Number of runs so far (one .log per run) and the best status recorded."""
    runs = len(list(out_dir.glob(f"{safe(pid)}__a*.log")))
    best = None
    for rec in out_dir.glob(f"{safe(pid)}__a*.json"):
        try:
            status = json.loads(rec.read_text())["verification"]["status"]
        except Exception:
            continue
        if status in FINAL:
            return runs, status
        best = best or status
    return runs, best


def ensure_clone(codebase: dict) -> None:
    """Clone the project once, under a per-repo lock, so parallel runs never race."""
    repo, ref = codebase["repo"], codebase.get("ref") or "main"
    dest = REPOS / repo.replace("/", "__")
    with _locks_guard:
        lock = _repo_locks.setdefault(repo, threading.Lock())
    with lock:
        if (dest / ".git").exists():
            return
        REPOS.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "clone", "--depth", "1", "--branch", ref, f"https://github.com/{repo}.git", str(dest)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            log(f"  clone failed for {repo}@{ref}: {r.stderr.strip().splitlines()[-1:]}")


def run_one(rec: dict, args, out_dir: Path) -> str:
    pid = rec["id"]
    while True:
        runs, status = attempts_for(out_dir, pid)
        if status in FINAL:
            return f"{pid} {status}"
        if runs >= args.max_attempts:
            return f"{pid} {status or 'no_record'} (gave up after {runs})"
        attempt = runs + 1
        if rec.get("codebase") and not args.dry_run:
            ensure_clone(rec["codebase"])
        record_path = out_dir / f"{safe(pid)}__a{attempt}.json"
        message = (
            f"ID: {pid}\nATTEMPT: {attempt}\n"
            f"RECORD: {record_path.relative_to(ROOT)}\n"
            f"TEACHER_MODEL: {args.model}\nTHINKING: {args.thinking}\n"
            "Follow the rules in your system prompt for this one prompt."
        )
        cmd = shlex.split(args.pipit) + [
            "-p", "--no-session",
            "--model", args.model,
            "--thinking", args.thinking,
            "--append-system-prompt", str(RULES),
            message,
        ]
        if args.dry_run:
            log(" ".join(shlex.quote(c) for c in cmd))
            return f"{pid} dry-run"
        log(f"{pid} attempt {attempt} ...")
        logfile = out_dir / f"{safe(pid)}__a{attempt}.log"
        with logfile.open("w") as fh:
            try:
                subprocess.run(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, timeout=args.timeout)
            except subprocess.TimeoutExpired:
                fh.write(f"\n[runner] timed out after {args.timeout}s\n")
        _, status = attempts_for(out_dir, pid)
        log(f"{pid} attempt {attempt} -> {status or 'no record written'}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--node", default="lib.http")
    ap.add_argument("--from", dest="start", help="first id, inclusive")
    ap.add_argument("--to", dest="end", help="last id, inclusive")
    ap.add_argument("--ids", nargs="*", help="explicit ids instead of a range")
    ap.add_argument("--model", default="deepseek/deepseek-v4.1-flash-1017")
    ap.add_argument("--thinking", default="medium")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=1800, help="seconds per run")
    ap.add_argument("--pipit", default=os.environ.get("PIPIT", DEFAULT_PIPIT))
    ap.add_argument("--dry-run", action="store_true", help="print the commands only")
    args = ap.parse_args()

    inp = ROOT / "data" / "answers" / f"{args.node}.input.jsonl"
    out_dir = ROOT / "data" / "answers" / args.node
    out_dir.mkdir(parents=True, exist_ok=True)
    records = [json.loads(line) for line in inp.open()]
    if args.ids:
        wanted = set(args.ids)
        records = [r for r in records if r["id"] in wanted]
    else:
        records = [r for r in records
                   if (not args.start or r["id"] >= args.start) and (not args.end or r["id"] <= args.end)]
    log(f"{len(records)} prompts, {args.workers} workers, model {args.model}, thinking {args.thinking}")

    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(run_one, r, args, out_dir) for r in records]
        for f in as_completed(futures):
            results.append(f.result())
    for line in sorted(results):
        log(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
