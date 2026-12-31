# Codebase pool

`codebase/` lists every Ballerina repo, package, Central package and BBE program that could be found,
together with its metadata and a category.
It is a catalog: **nothing is cloned and no page is scraped**.

The pool was produced once, as data. It is not a pipeline command. Collected 2026-11-27:

| | Count |
|---|---|
| Repos | 6,060: 5,452 git-tree listings, 593 `collect-repos` snapshots, 15 read at the root only |
| Entries | 15,022: 11,057 packages, 1,042 examples, 314 test packages, 819 repo-only, 1,206 Central-only, 584 BBE |
| Ballerina Central | 2,207 packages: 1,001 matched to a repo folder, 1,206 not matched (most list no source repo) |
| Categories | complete_current 7,034 · complete_outdated 6,052 · legacy 1,150 · incomplete 516 · not_a_project 206 · archived 64 |
| Duplicates | 1,678 entries (`duplicate_of` set) |

Search matches that were not about the language were dropped (851 repos). So were 23 repos that Central
names as sources but that no longer exist.

## Where entries come from

| Source | How | What it adds |
|---|---|---|
| GitHub orgs | search `org:ballerina-platform`, `org:ballerina-guides`, `org:ballerina-attic`, `org:wso2` (Ballerina), `org:wso2-enterprise` (forks and archived repos included) | the official repos, including tooling (`match_reasons: org:<name>`) |
| GitHub topics | `topic:ballerina`, `ballerina-lang`, `ballerinalang`, `ballerina-language`, `ballerina-platform` | community repos tagged as Ballerina |
| GitHub language | `language:Ballerina` (forks left out), split by creation date past the 1000-result cap | every repo whose main language is Ballerina |
| GitHub name | `ballerina` / `ballerinalang` in name, description or topics | Ballerina repos written mostly in other languages; matches that are not about the language (ballet, …) are dropped |
| Ballerina Central | `GET /2.0/registry/packages` (latest version of each package) | published packages: version, Ballerina version, pulls, licence, keywords; their source repos are added too |
| Ballerina by Example | the BBE pages `sftgen scrape` already read | one entry per BBE program in `ballerina-distribution/examples/` |
| collect-repos snapshots | `repos` / `repo_files` in `pipeline.db` | every package folder of the repos already snapshotted, with `.bal` counts and lines of code |

For each package folder the pipeline reads only two small files: `Ballerina.toml` and `Dependencies.toml`.

`dependencies.packages` lists every package in `Dependencies.toml`, which includes indirect ones
(importing `http` brings in `jwt`, `oauth2`, `mime`, ...). `dependencies.direct` lists only the
packages the package imports itself (5,706 entries have one). It is what prompt generation uses
to link a project to graph nodes ([prompt_generation.md](prompt_generation.md)).

## File layout

| File | Lines | Contents |
|---|---|---|
| `codebase/codebase_pool.jsonl` | 15,022 | one entry per line: a package, example, test package, repo, Central package or BBE program |
| `codebase/codebase_repos.jsonl` | 6,060 | one GitHub repo per line |
| `codebase/codebase_pool_metadata.json` | | when and how the pool was collected, the queries and the counts |

An entry links to its repo by `repo`, which is the repo's `full_name`:

```python
import json

repos = {r["full_name"]: r for r in map(json.loads, open("codebase/codebase_repos.jsonl"))}
for line in open("codebase/codebase_pool.jsonl"):
    entry = json.loads(line)
    repo = repos.get(entry["repo"] or "")   # None for BBE programs and unmatched Central packages
```

```json
{"id": "gh:owner/name:path", "entry_kind": "package", "repo": "owner/name", "category": "complete_current", ...}
```

The full field list is in [codebase_pool.schema.json](codebase_pool.schema.json). Its root describes an
entry line; `#/$defs/repo` describes a repo line and `#/$defs/metadata` the metadata file.

`.gitignore` ignores `*.jsonl` except `codebase/*.jsonl`, so these files are tracked.

### Entries

Each repo appears once in `codebase_repos.jsonl`. An entry is one Ballerina package:

- A monorepo gives one entry per folder that has its own `Ballerina.toml`, and each entry links to its parent repo.
- A repo with no package gives one `repo` entry.

| `entry_kind` | Meaning |
|---|---|
| `package` | a folder with a `Ballerina.toml` |
| `example` | a package under `examples/`, `samples/`, `demos/`, `guides/`, … |
| `test_package` | a package under `tests/`, `ballerina-tests/`, `integration-tests/`, `load-tests/`, … |
| `repo` | a repo where no package was found |
| `central_package` | on Central, but its source was not found among the repos |
| `bbe` | a Ballerina by Example program |

`Ballerina.toml` files under test resources or fixtures are not listed. These include `src/test`, `resources`, `test-resources` and `testdata`. Each repo counts them in `skipped_fixture_packages`.

When the same `org/name/version` appears in several repos (copies, forks), `duplicate_of` points the later entries at the first one.

The Ballerina version is taken from the first of these that gives one:

1. `Dependencies.toml` `distribution-version` (the version that last built the package);
2. `Ballerina.toml` `distribution`;
3. Central `ballerinaVersion`.

## Categories

The rules run in order, and the first one that matches decides the category.

| Category | Rule |
|---|---|
| `not_a_project` | a repo with no `Ballerina.toml` and no `.bal` files, or whose main language is not Ballerina (tooling, docs). |
| `archived` | the GitHub repo is archived, or the Central package is deprecated |
| `legacy` | Ballerina 0.x or 1.x (`[project]` / `org-name` toml), a Swan Lake preview (`slalpha`, `slbeta`, `2.0.0`), most `.bal` files in pre-Swan Lake syntax, or `.bal` code with no `Ballerina.toml` last pushed before Swan Lake GA (2022-02-01) |
| `incomplete` | a `Ballerina.toml` that does not parse, a `Ballerina.toml` with no `.bal` files, `.bal` files with no `Ballerina.toml`, or a repo under 3 KB |
| `complete_outdated` | a Swan Lake package on 2201.0–2201.9; or no version found and no push since 2024-06-01 (`low`) |
| `complete_current` | a package on 2201.10 or later; or no version found but pushed since 2024-06-01 (`low`) |
| `unclassified` | a repo with no `Ballerina.toml` at its root whose sub-folders were not scanned (no `GITHUB_TOKEN`) |

Each entry also carries:

- `confidence`: `high`, `medium` or `low`;
- `category_reasons`: the facts used;
- `signals`: the raw inputs, so the category can be recomputed with other rules.

"Complete" means only that the metadata looks like a whole package. Nothing is compiled at this stage.
