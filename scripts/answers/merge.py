#!/usr/bin/env python3
"""Merge per-attempt answer records into one JSONL per node.

Writes:
  data/answers/<node>.jsonl      the best record per prompt (one line per id)
  data/answers/<node>.all.jsonl  every valid attempt, failed ones included

Best = first by status (build_ok, no_code, baseline_broken, no_repo,
build_failed), then the latest attempt. Records whose user turn does not match
the input prompt, or whose answer is empty, are reported and left out.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RANK = {"build_ok": 0, "no_code": 1, "baseline_broken": 2, "no_repo": 3, "build_failed": 4}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--node", default="lib.http")
    args = ap.parse_args()

    base = ROOT / "data" / "answers"
    prompts = {r["id"]: r for r in map(json.loads, (base / f"{args.node}.input.jsonl").open())}
    valid, bad = [], []
    for path in sorted((base / args.node).glob("*.json")):
        try:
            rec = json.loads(path.read_text())
            msgs = rec["messages"]
            src = prompts[rec["id"]]
            ok = (len(msgs) == 2 and msgs[0]["role"] == "user" and msgs[1]["role"] == "assistant"
                  and msgs[0]["content"] == src["prompt"] and msgs[1]["content"].strip()
                  and rec["verification"]["status"] in RANK)
        except Exception as e:  # noqa: BLE001
            bad.append(f"{path.name}: {e}")
            continue
        if ok:
            valid.append(rec)
        else:
            bad.append(f"{path.name}: wrong roles, changed prompt, empty answer or unknown status")

    best: dict[str, dict] = {}
    for rec in valid:
        key = (RANK[rec["verification"]["status"]], -rec.get("attempt", 0))
        cur = best.get(rec["id"])
        if cur is None or key < (RANK[cur["verification"]["status"]], -cur.get("attempt", 0)):
            best[rec["id"]] = rec

    def dump(path: Path, recs) -> None:
        with path.open("w") as fh:
            for r in recs:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    dump(base / f"{args.node}.jsonl", [best[i] for i in sorted(best)])
    dump(base / f"{args.node}.all.jsonl", sorted(valid, key=lambda r: (r["id"], r.get("attempt", 0))))

    print(f"prompts {len(prompts)}  answered {len(best)}  missing {len(prompts) - len(best)}  "
          f"attempt records {len(valid)}  rejected {len(bad)}")
    for status, n in Counter(r["verification"]["status"] for r in best.values()).most_common():
        print(f"  {status:16} {n}")
    for line in bad[:20]:
        print("  rejected:", line)


if __name__ == "__main__":
    main()
