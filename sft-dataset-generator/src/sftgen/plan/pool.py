"""The codebase pool as the planner sees it: eligible entries and the graph nodes each one touches.

`codebase/codebase_pool.jsonl` (one entry per line) and `codebase/codebase_repos.jsonl` (one repo
per line) are a metadata catalog: nothing here reads code. An entry is **eligible** for codebase
prompts when it passes every rule in `prompts.codebase` (category, not a duplicate, an entry kind
the harness can fetch, a permissive licence, a direct import that maps to a node in scope, and at
most `max_per_repo` per repo). Every rule that removes an entry is counted, so the plan shows
where the pool went.

Nodes per entry:
* **uses**: nodes whose `modules` include one of the entry's direct imports
  (`dependencies.direct`), plus the concept nodes those nodes use (one edge);
* **lacks**: nodes one `uses` edge away from a used node that the project does not import.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from balpipe_common.config import CodebasePromptsCfg, Settings


@dataclass
class Entry:
    id: str
    data: dict[str, Any]
    repo: dict[str, Any]
    licence: str | None
    uses: list[str] = field(default_factory=list)    # node ids, sorted
    lacks: list[str] = field(default_factory=list)

    @property
    def outdated(self) -> bool:
        return self.data.get("category") == "complete_outdated"

    @property
    def has_tests(self) -> bool:
        return bool((self.data.get("content") or {}).get("has_tests"))

    @property
    def imports(self) -> list[str]:
        return list((self.data.get("dependencies") or {}).get("direct") or [])

    def pointer(self) -> dict[str, Any]:
        """Where the harness fetches the code: repo@ref:path, plus what it needs to know about it."""
        d = self.data
        return {"entry_id": self.id, "repo": d.get("repo"), "path": d.get("path") or "", "ref": d.get("ref"),
                "url": d.get("url"), "category": d.get("category"), "ballerina_version": d.get("ballerina_version"),
                "licence": self.licence}

    def card(self, max_imports: int) -> str:
        """The project card the writer and the reviewer see (metadata only, never code)."""
        d, pkg, content = self.data, self.data.get("package") or {}, self.data.get("content") or {}
        name = pkg.get("name") or d.get("name") or self.id
        lines = [f"Project: {name}" + (f" (folder `{d['path']}` of {d.get('repo')})" if d.get("path")
                                       else f" ({d.get('repo')})")]
        desc = (self.repo.get("description") or "").strip()
        if desc:
            lines.append(f"Repository description: {desc[:300]}")
        if d.get("ballerina_version"):
            lines.append(f"Ballerina version it was last built with: {d['ballerina_version']}"
                         + (" (older than the current Swan Lake release)" if self.outdated else ""))
        imports = self.imports
        if imports:
            more = f" and {len(imports) - max_imports} more" if len(imports) > max_imports else ""
            lines.append(f"Imports: {', '.join(imports[:max_imports])}{more}")
        if content.get("bal_files"):
            loc = f", about {content['loc']} lines" if content.get("loc") else ""
            lines.append(f"Size: {content['bal_files']} .bal files{loc}")
        lines.append("Tests: " + ("yes" if self.has_tests else "none"))
        if self.repo.get("topics"):
            lines.append(f"Topics: {', '.join(self.repo['topics'][:8])}")
        return "\n".join(lines)


@dataclass
class Pool:
    entries: list[Entry]
    excluded: Counter[str]
    total: int
    meta: dict[str, Any]

    @property
    def eligible(self) -> int:
        return len(self.entries)


def _licence(entry: dict[str, Any], repo: dict[str, Any]) -> str | None:
    if repo.get("license_spdx") and repo["license_spdx"] != "NOASSERTION":
        return str(repo["license_spdx"])
    lic = (entry.get("package") or {}).get("license")
    if isinstance(lic, list) and lic:
        lic = lic[0]
    if isinstance(lic, str) and lic:
        return lic
    central = (entry.get("central") or {}).get("licenses") or []
    return str(central[0]) if central else None


def _hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()[:16]


def module_index(nodes: dict[str, dict[str, Any]], scope: set[str]) -> dict[str, list[str]]:
    """Module (org/name) -> node ids in scope that list it."""
    out: dict[str, list[str]] = {}
    for nid in sorted(scope):
        for m in nodes[nid].get("modules") or []:
            out.setdefault(m, []).append(nid)
    return out


def match_nodes(imports: list[str], modules: dict[str, list[str]]) -> set[str]:
    """Nodes for direct imports: exact module, or a sub-module (`ballerinax/mysql.driver` -> `ballerinax/mysql`)."""
    found: set[str] = set()
    for imp in imports:
        if imp in modules:
            found.update(modules[imp])
            continue
        base = imp
        while "." in base.split("/", 1)[-1]:
            base = base.rsplit(".", 1)[0]
            if base in modules:
                found.update(modules[base])
                break
    return found


def load_pool(s: Settings, nodes: dict[str, dict[str, Any]], edges: list[dict[str, Any]],
              scope: set[str]) -> Pool | None:
    cfg: CodebasePromptsCfg = s.prompts.codebase
    pool_path, repos_path = s.path(cfg.pool), s.path(cfg.repos)
    if not cfg.enabled or not pool_path.is_file():
        return None
    repos = {}
    if repos_path.is_file():
        with open(repos_path, encoding="utf-8") as f:
            repos = {r["full_name"]: r for r in map(json.loads, f) if r.get("full_name")}
    meta_path = pool_path.with_name("codebase_pool_metadata.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    info = {"file": cfg.pool, "sha256": _hash(pool_path), "generated_at": meta.get("generated_at"),
            "schema_version": meta.get("schema_version")}

    modules = module_index(nodes, scope)
    uses_out: dict[str, set[str]] = {}
    for e in edges:
        if e.get("rel") == "uses":
            uses_out.setdefault(e["source"], set()).add(e["target"])
    allowed = {x.lower() for x in cfg.licences}
    excluded: Counter[str] = Counter()
    per_repo: Counter[str] = Counter()
    out: list[Entry] = []
    total = 0
    with open(pool_path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            total += 1
            d = json.loads(line)
            repo = repos.get(d.get("repo") or "", {})
            if d.get("category") not in cfg.categories:
                excluded[f"category {d.get('category')}"] += 1
                continue
            if d.get("duplicate_of"):
                excluded["duplicate"] += 1
                continue
            if d.get("entry_kind") not in cfg.entry_kinds or not d.get("repo"):
                excluded[f"entry kind {d.get('entry_kind')}"] += 1
                continue
            lic = _licence(d, repo)
            if lic is None and not cfg.allow_unknown_licence:
                excluded["unknown licence"] += 1
                continue
            if lic is not None and lic.lower() not in allowed:
                excluded["licence not permissive"] += 1
                continue
            imports = list((d.get("dependencies") or {}).get("direct") or [])
            used = match_nodes(imports, modules)
            if not used:
                excluded["no direct import in scope" if imports else "no direct imports known"] += 1
                continue
            if per_repo[d["repo"]] >= cfg.max_per_repo:
                excluded["over max_per_repo"] += 1
                continue
            per_repo[d["repo"]] += 1
            concepts = {t for n in used for t in uses_out.get(n, ()) if t in scope
                        and nodes[t].get("type") == "concept"}
            lacks = {t for n in used for t in uses_out.get(n, ()) if t in scope and t not in used
                     and t not in concepts and nodes[t].get("modules")}
            out.append(Entry(d["id"], d, repo, lic, sorted(used | concepts), sorted(lacks)))
    out.sort(key=lambda e: e.id)
    return Pool(out, excluded, total, info)
