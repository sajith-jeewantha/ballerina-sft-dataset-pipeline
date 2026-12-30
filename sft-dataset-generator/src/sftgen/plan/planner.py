"""Coverage planner: which prompts the graph and the codebase pool need, as units with open slots.

A **unit** is what one writer call works on: the items it covers, its slots (task type x
difficulty) and, for codebase prompts, the project. Kinds (docs/prompt_generation.md):

* `single`: one item. Budget by the node's priority (`prompts.budgets`), split over the task mix
  (largest remainder) and the item's own difficulties (round-robin).
* `same_node`, `linked`, `prerequisite`, `comparison`, `scenario`: several items, from one node,
  one graph edge or a topic and the nodes it uses (`prompts.kinds`). One slot per unit; the
  combinations rotate through the items so every item of a node or edge gets used.
* `codebase`: a project from the codebase pool (`prompts.codebase`, `sftgen.plan.pool`) and the
  items its project uses or lacks. The item picked is the one with the fewest codebase prompts so
  far, so they spread over the graph.

A slot is filled by an accepted prompt. Rejected and duplicate prompts leave it open for a
gap-fill round, up to `prompts.max_rounds` writer calls per unit. No model calls here: `plan()` is
what `plan-prompts` prints and `generate-prompts` works through.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from balpipe_common.config import ConfigError, KindCfg, PromptsCfg, Settings
from balpipe_common.db import Database

from sftgen.plan.pool import Entry, Pool, load_pool

PRIORITY_ORDER = {"core": 0, "important": 1, "long_tail": 2}


GRAPH_KINDS = ("same_node", "linked", "prerequisite", "comparison", "scenario")
KINDS = ("single", *GRAPH_KINDS, "codebase")
CODEBASE_TASK_TYPES = {"extend": "write_code", "add_feature": "write_code", "add_tests": "write_code",
                       "upgrade": "fix_code", "explain": "explain"}


@dataclass
class Unit:
    id: str                                        # item:<ref> | node:… | edge:… | topic:… | entry:…
    kind: str
    items: list[dict[str, Any]]                    # graph_items rows; items[0] is the primary
    nodes: dict[str, dict[str, Any]]               # node id -> node, for every item
    slots: list[tuple[str, str]]                   # planned (task_type, difficulty)
    accepted: Counter[tuple[str, str]] = field(default_factory=Counter)
    rounds: int = 0                                # writer calls made so far
    edge: dict[str, Any] | None = None             # the graph edge a linked/prerequisite/comparison unit uses
    entry: Entry | None = None                     # the project of a codebase unit
    task: str | None = None                        # codebase task: extend | add_feature | upgrade | ...

    @property
    def ref(self) -> str:
        return str(self.items[0]["ref"])

    @property
    def item(self) -> dict[str, Any]:
        return self.items[0]

    @property
    def node(self) -> dict[str, Any]:
        return self.nodes[self.items[0]["node_id"]]

    @property
    def covers(self) -> list[str]:
        return [str(i["ref"]) for i in self.items]

    @property
    def context_mode(self) -> str:
        return "codebase" if self.entry is not None else "standalone"

    def context(self) -> dict[str, Any] | None:
        if self.entry is None:
            return None
        return {"task": self.task, **self.entry.pointer()}

    @property
    def missing(self) -> list[tuple[str, str]]:
        """Planned slots not yet filled by an accepted prompt, in plan order."""
        left = Counter(self.slots) - self.accepted
        out = []
        for slot in self.slots:
            if left[slot] > 0:
                out.append(slot)
                left[slot] -= 1
        return out


ItemPlan = Unit  # the name M5 used


def _h(text: str) -> int:
    return int(hashlib.sha1(text.encode()).hexdigest()[:8], 16)


def _rotate(seq: list[Any], j: int, k: int) -> list[Any]:
    """k distinct consecutive elements of seq, starting at j*k (wrapping)."""
    n = len(seq)
    return [seq[(j * k + i) % n] for i in range(min(k, n))]


def task_sequence(n: int, mix: dict[str, float]) -> list[str]:
    """n task types in proportion to the mix (largest remainder), interleaved."""
    total = sum(mix.values()) or 1.0
    exact = {t: n * w / total for t, w in mix.items()}
    counts = {t: math.floor(v) for t, v in exact.items()}
    for t in sorted(exact, key=lambda t: (-(exact[t] - counts[t]), list(mix).index(t)))[: n - sum(counts.values())]:
        counts[t] += 1
    out: list[str] = []
    while len(out) < n:
        for t in mix:
            if counts[t] > 0:
                out.append(t)
                counts[t] -= 1
    return out


def slots_for(priority: str, difficulties: list[str], cfg: PromptsCfg) -> list[tuple[str, str]]:
    n = cfg.budgets.get(priority, 0)
    diffs = difficulties or ["intermediate"]
    return [(task, diffs[i % len(diffs)]) for i, task in enumerate(task_sequence(n, cfg.task_mix))]


def load_graph(s: Settings) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Nodes (id -> {title, summary, modules, out_of_scope, priority, type}) and edges from graph/graph.json."""
    data = json.loads(s.path(s.graph.path).read_text(encoding="utf-8"))
    nodes = {n["id"]: {"id": n["id"], "title": n.get("title", ""), "summary": n.get("summary", ""),
                       "modules": n.get("modules") or [], "out_of_scope": n.get("out_of_scope") or [],
                       "priority": n.get("priority", ""), "type": n.get("type", "")}
             for n in data.get("nodes", [])}
    edges = [e for e in data.get("edges", []) if e.get("source") in nodes and e.get("target") in nodes]
    return nodes, edges


def load_nodes(s: Settings) -> dict[str, dict[str, Any]]:
    return load_graph(s)[0]


class _Builder:
    def __init__(self, s: Settings, db: Database) -> None:
        self.cfg = s.prompts
        if not db.scalar("SELECT COUNT(*) FROM graph_items"):
            raise ConfigError("the graph isn't loaded: run `sftgen graph sync` first")
        self.nodes, self.edges = load_graph(s)
        unknown = [n for n in self.cfg.nodes if n not in self.nodes]
        if unknown:
            raise ConfigError(f"prompts.nodes has ids that aren't in the graph: {unknown}")
        unknown_kinds = [k for k in self.cfg.kinds if k not in GRAPH_KINDS]
        if unknown_kinds:
            raise ConfigError(f"prompts.kinds has unknown kinds: {unknown_kinds} (known: {list(GRAPH_KINDS)})")
        self.scope = list(self.cfg.nodes or sorted(self.nodes))
        self.in_scope = set(self.scope)
        self.order = {n: i for i, n in enumerate(self.scope)}
        self.items: dict[str, list[dict[str, Any]]] = {}
        for r in db.query("SELECT * FROM graph_items WHERE status != 'retired' ORDER BY ref"):
            self.items.setdefault(r["node_id"], []).append(dict(r))
        self.by_ref = {i["ref"]: i for its in self.items.values() for i in its}
        self.s = s
        self.pool: Pool | None = None

    def prio(self, node_id: str) -> str:
        return str(self.nodes[node_id].get("priority", ""))

    def node_items(self, node_id: str, ids: list[str] | None = None) -> list[dict[str, Any]]:
        its = self.items.get(node_id, [])
        if ids:
            picked = [i for i in its if i["item_id"] in ids]
            if picked:
                return picked
        return its

    def unit(self, uid: str, kind: str, items: list[dict[str, Any]], slots: list[tuple[str, str]],
             **kw: Any) -> Unit:
        return Unit(uid, kind, items, {i["node_id"]: self.nodes[i["node_id"]] for i in items}, slots, **kw)

    # -- single --------------------------------------------------------------------------- #
    def singles(self) -> list[Unit]:
        rows = [i for n in self.scope for i in self.items.get(n, [])]
        rows.sort(key=lambda r: (PRIORITY_ORDER.get(r["priority"], 9), self.order[r["node_id"]], r["ref"]))
        out = []
        for it in rows:
            slots = slots_for(it["priority"], json.loads(it["difficulty"] or "[]"), self.cfg)
            if slots:
                out.append(self.unit(f"item:{it['ref']}", "single", [it], slots))
        return out

    # -- multi-item kinds ----------------------------------------------------------------- #
    def _slots(self, group: str, n: int, kc: KindCfg) -> list[tuple[str, str]]:
        seq = task_sequence(n, kc.tasks or self.cfg.task_mix)
        r = _h(group) % max(1, len(seq))
        seq = seq[r:] + seq[:r]
        return [(t, ("intermediate", "advanced")[(j + _h(group)) % 2]) for j, t in enumerate(seq)]

    def _combos(self, kind: str, group: str, n: int, kc: KindCfg,
                make: Any) -> list[Unit]:
        """Up to n units with distinct item sets; make(j) -> (items, extra kwargs) or None."""
        out: list[Unit] = []
        seen: set[frozenset[str]] = set()
        slots = self._slots(group, n, kc)
        for j in range(n):
            made = make(j)
            if not made:
                continue
            items, kw = made
            items = list({i["ref"]: i for i in items}.values())
            key = frozenset(i["ref"] for i in items)
            if len(items) < 2 or key in seen:
                continue
            seen.add(key)
            out.append(self.unit(f"{group}:{j}", kind, items, [slots[j]], **kw))
        return out

    def same_node(self, kc: KindCfg) -> list[Unit]:
        out = []
        for nid in self.scope:
            its = self.items.get(nid, [])
            n = kc.units.get(self.prio(nid), 0)
            if len(its) >= 2 and n:
                k = min(kc.size, len(its))
                out += self._combos("same_node", f"node:{nid}", n, kc, lambda j, its=its, k=k: (_rotate(its, j, k), {}))
        return out

    def edge_kind(self, kind: str, kc: KindCfg) -> list[Unit]:
        out = []
        for e in self.edges:
            src, tgt = e["source"], e["target"]
            if e.get("rel") not in kc.rels or src not in self.in_scope or tgt not in self.in_scope:
                continue
            n = kc.units.get(self.prio(src), 0)
            S, T = self.node_items(src, e.get("via")), self.node_items(tgt, e.get("target_items"))
            if not n or not S or not T:
                continue
            a = 1 if kind != "linked" else max(1, min(len(S), kc.size - 1))
            b = max(1, kc.size - a) if kind == "linked" else 1
            edge = {"source": src, "target": tgt, "rel": e["rel"], "via": e.get("via") or [],
                    "target_items": e.get("target_items") or []}
            out += self._combos(kind, f"edge:{src}>{e['rel']}>{tgt}", n, kc,
                                lambda j, S=S, T=T, a=a, b=b, edge=edge: (_rotate(S, j, a) + _rotate(T, j, b),
                                                                          {"edge": edge}))
        return out

    def scenario(self, kc: KindCfg) -> list[Unit]:
        out = []
        for nid in self.scope:
            if self.nodes[nid].get("type") != "topic":
                continue
            n = kc.units.get(self.prio(nid), 0)
            used = [e for e in self.edges if e["source"] == nid and e.get("rel") == "uses"
                    and e["target"] in self.in_scope and self.items.get(e["target"])]
            if not n or not used:
                continue
            own = self.items.get(nid, [])
            k = kc.size - (1 if own else 0)

            def make(j: int, own: list = own, used: list = used, k: int = k) -> Any:
                picked = _rotate(own, j, 1) if own else []
                for e in _rotate(used, j, k):
                    picked += _rotate(self.node_items(e["target"], e.get("target_items")), j, 1)
                return picked, {}
            out += self._combos("scenario", f"topic:{nid}", n, kc, make)
        return out

    # -- codebase ------------------------------------------------------------------------- #
    def codebase(self) -> list[Unit]:
        cc = self.cfg.codebase
        self.pool = load_pool(self.s, self.nodes, self.edges, self.in_scope)
        if self.pool is None or not cc.per_entry:
            return []
        planned: Counter[str] = Counter()

        def expand(specs: list[str]) -> list[dict[str, Any]]:
            """Item refs (node#item) and node ids -> graph items."""
            out = [self.by_ref[x] for x in specs if "#" in x and x in self.by_ref]
            return out + [i for x in specs if "#" not in x for i in self.items.get(x, [])]

        upgrade_items, test_items = expand(cc.upgrade_items), expand(cc.test_items)

        def pick(node_ids: list[str] | None, salt: str, libraries_only: bool = False,
                 cands: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
            if cands is None:
                cands = [i for nid in node_ids or [] if not libraries_only or self.nodes[nid].get("modules")
                         for i in self.items.get(nid, [])]
            if not cands:
                return None
            best = min(cands, key=lambda i: (planned[i["ref"]], PRIORITY_ORDER.get(i["priority"], 9),
                                             _h(salt + i["ref"])))
            planned[best["ref"]] += 1
            return best

        entries = sorted(self.pool.entries, key=lambda e: (_h(e.id), e.id))
        if cc.max_entries:
            entries = entries[: cc.max_entries]
        out = []
        for entry in entries:
            for n in range(cc.per_entry):
                salt = f"{entry.id}:{n}"
                rotation = cc.outdated_tasks if entry.outdated else cc.current_tasks
                fits = [t for t in rotation if (t != "add_tests" or (not entry.has_tests and test_items))
                        and (t != "add_feature" or entry.lacks) and t in CODEBASE_TASK_TYPES]
                if not fits:
                    continue
                task = fits[(_h(entry.id) + n) % len(fits)]
                items: list[dict[str, Any]] = []
                if task == "upgrade":
                    items = [x for x in (pick(entry.uses, salt, libraries_only=True) or pick(entry.uses, salt),
                                         pick(None, salt, cands=upgrade_items)) if x]
                elif task == "add_tests":
                    items = [x for x in (pick(None, salt, cands=test_items), pick(entry.uses, salt)) if x]
                elif task == "add_feature":
                    items = [x for x in (pick(entry.lacks, salt),) if x]
                else:
                    items = [x for x in (pick(entry.uses, salt),) if x]
                if not items:
                    continue
                diff = "advanced" if task == "upgrade" else ("intermediate", "advanced")[(_h(salt)) % 2] \
                    if task == "add_feature" else "intermediate"
                out.append(self.unit(f"entry:{entry.id}:{n}", "codebase", items,
                                     [(CODEBASE_TASK_TYPES[task], diff)], entry=entry, task=task))
        return out

    def build(self) -> list[Unit]:
        units = self.singles()
        for kind, kc in self.cfg.kinds.items():
            if kind == "same_node":
                units += self.same_node(kc)
            elif kind == "scenario":
                units += self.scenario(kc)
            else:
                units += self.edge_kind(kind, kc)
        return units + self.codebase()


def plan_with_pool(s: Settings, db: Database) -> tuple[list[Unit], Pool | None]:
    b = _Builder(s, db)
    units = b.build()
    cfg = s.prompts
    unit_key = "COALESCE(unit_id, 'item:' || ref)"
    mine = "set_name = ? AND (unit_id IS NOT NULL OR context_mode = 'standalone')"
    accepted: dict[str, Counter[tuple[str, str]]] = {}
    for r in db.query(f"SELECT {unit_key} AS u, task_type, difficulty, COUNT(*) AS n FROM prompts WHERE {mine} "
                      "AND status = 'accepted' AND eval_overlap IS NULL GROUP BY 1, 2, 3", (cfg.set_name,)):
        accepted.setdefault(r["u"], Counter())[(r["task_type"], r["difficulty"])] += r["n"]
    rounds = {r[0]: r[1] for r in db.query(f"SELECT {unit_key}, MAX(round) FROM prompts WHERE {mine} GROUP BY 1",
                                           (cfg.set_name,))}
    for u in units:
        u.accepted = accepted.get(u.id, Counter())
        u.rounds = rounds.get(u.id, 0)
    return units, b.pool


def plan(s: Settings, db: Database) -> list[Unit]:
    return plan_with_pool(s, db)[0]


def summary(plans: list[Unit], cfg: PromptsCfg, pool: Pool | None = None) -> dict[str, Any]:
    keys = ("units", "budget", "accepted", "missing", "given_up")
    by_node: dict[str, dict[str, int]] = {}
    by_kind: dict[str, dict[str, int]] = {}
    covered: set[str] = set()
    entries_planned: set[str] = set()
    entries_accepted: set[str] = set()
    for p in plans:
        filled = sum(min(n, Counter(p.slots)[k]) for k, n in p.accepted.items())
        miss = len(p.missing)
        given_up = miss if miss and p.rounds >= cfg.max_rounds else 0
        d = by_node.setdefault(p.item["node_id"], {"items": 0, "budget": 0, "accepted": 0, "missing": 0,
                                                   "given_up": 0})
        if p.kind == "single":
            d["items"] += 1
        d["budget"] += len(p.slots)
        d["accepted"] += filled
        d["missing"] += miss
        d["given_up"] += given_up
        k = by_kind.setdefault(p.kind, dict.fromkeys(keys, 0))
        for name, v in zip(keys, (1, len(p.slots), filled, miss, given_up)):
            k[name] += v
        covered.update(p.covers)
        if p.entry is not None:
            entries_planned.add(p.entry.id)
            if filled:
                entries_accepted.add(p.entry.id)
    totals = {k: sum(d[k] for d in by_node.values()) for k in ("items", "budget", "accepted", "missing", "given_up")}
    out: dict[str, Any] = {"set": cfg.set_name, "nodes": by_node, **totals, "kinds": by_kind,
                           "covered_items": len(covered)}
    if pool is not None:
        out["pool"] = {"entries": pool.total, "eligible": pool.eligible, "planned": len(entries_planned),
                       "with_accepted": len(entries_accepted), "excluded": dict(pool.excluded.most_common()),
                       **pool.meta}
    return out
