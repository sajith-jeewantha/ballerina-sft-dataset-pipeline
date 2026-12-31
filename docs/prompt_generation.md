# Prompt generation: knowledge graph + codebase pool

This page is the plan for `plan-prompts` / `generate-prompts`. It covers **inputs only**: the
prompts a developer would send. Answers come later, from the answer harness, which reads the
prompt record, fetches the referenced code when there is one and writes and checks the answer.

## Goals

1. **Cover the whole knowledge graph.** Every item gets prompts of its own, and the graph's edges
   give prompts that need several items together, as real requests do.
2. **Use the codebase pool.** Part of the prompts are about a real project from
   `codebase/codebase_pool.jsonl`. The prompt is written from the project's metadata, and the
   record points at the project (repo, path, commit) so the harness can fetch the code.
3. **Keep only good prompts.** Every prompt is grounded, filtered and reviewed by a second model
   of a different family. Each prompt records what it covers and why it was accepted or rejected.

What is not done here: no code is fetched, nothing is built with `bal`, no eval split is made, no
answers are written.

## Inputs

| Input | What the planner uses |
|---|---|
| `graph/graph.json` (via `graph_items` in the DB) | nodes (priority, modules, summary, out of scope), items (text, difficulty, sources) and edges (`rel`, `via` items, `target_items`) |
| `codebase/codebase_pool.jsonl` + `codebase_repos.jsonl` | entries: category, Ballerina version, direct imports (`dependencies.direct`), size, tests, licence, repo description |
| `config/pipeline.yaml` `prompts:` | scope, budgets, the kinds and their task mix, the codebase settings |

## Prompt kinds

Each planned unit has a **kind**, the items it **covers** and, for codebase prompts, a **project**.

| Kind | Built from | Covers | Typical request |
|---|---|---|---|
| `single` | one item | 1 item | "Set a 30 s timeout on my `http:Client`" |
| `same_node` | 2–3 items of one node | 2–3 items of a node | "A resource with a path parameter that binds a JSON payload to a record" |
| `linked` | a `uses` / `implements` edge, with its `via` and `target_items` | items on both ends | "An HTTP service that reads orders with `persist`" |
| `prerequisite` | a `requires` edge | one item of each node | "Why does my record need to be closed for JSON binding?" |
| `comparison` | an `alternative_to` / `related` edge | one item of each node | "Kafka or RabbitMQ for this case, and why?" |
| `scenario` | a `topic` node and the nodes it uses | a topic item + one item of 2–3 used nodes | "A REST API with JWT auth, a MySQL table and pagination" |
| `codebase` | a pool entry and graph items its project uses or lacks | 1–2 items + the project | "Add retries to the outgoing client in my claims service" |

Combinations rotate through the items so that, across units, every item of a node or edge gets used.

### Codebase prompts

**Eligible entries** (each rule is in `prompts.codebase`, and the plan reports how many entries each rule removes):

- `complete_current` or `complete_outdated`;
- not a duplicate (`duplicate_of` unset);
- an entry kind whose code the harness can fetch from GitHub (`package`, `example`, `test_package`). BBE programs are
  left out because they are an eval suite, and Central-only packages because they have no repo;
- a permissive licence (repo SPDX, `Ballerina.toml` `license` or the Central licence). Unknown
  licences are left out unless `allow_unknown_licence` is on, since the harness will copy their code
  into training samples;
- at least one direct import that maps to a graph node in scope;
- at most `max_per_repo` entries per repo, so big monorepos (openapi-connectors) do not dominate;
- `max_entries` caps how many are used (spread by a hash of the entry id; 150 for the pilot, 0 = all).

What the rules leave, for every node in scope (the plan prints this):

| Rule | Entries removed |
|---|---|
| unknown licence | 6,160 |
| no `Dependencies.toml`, so no direct imports known | 2,279 |
| duplicate | 1,641 |
| legacy / incomplete / not a project / archived | 1,150 / 516 / 206 / 64 |
| Central-only / BBE | 1,011 / 584 |
| over `max_per_repo` | 459 |
| licence not permissive (GPL, MPL, ...) | 23 |
| **eligible** | **926** (3,671 with `allow_unknown_licence: true`) |

**Entry → nodes.**
- *Uses*: nodes whose `modules` include one of the entry's direct imports, plus the `concept`
  nodes those nodes use (one edge).
- *Lacks*: nodes one `uses` edge away that the project does not import.

**Task per entry.** It rotates (by a hash of the entry id) over the tasks that fit the project:
`current_tasks` for current projects, and `outdated_tasks` for outdated ones. Outdated projects
only get tasks that don't build new code on the old version.

| Task | Fits | Covers | `task_type` |
|---|---|---|---|
| `extend` | current | an item of a node it uses | `write_code` |
| `add_feature` | current, and it lacks a linked library | an item of a node it lacks | `write_code` |
| `add_tests` | current, with no tests | one of `test_items` (`lib.test`, `bal test` basics), plus an item it uses | `write_code` |
| `explain` | current or outdated | an item of a node it uses | `explain` |
| `upgrade` | outdated | an item of a library it uses, plus one of `upgrade_items` (distribution upgrade, minor updates, version compatibility, `bal dist`) | `fix_code` |

Within a node, the item chosen is the one with the fewest codebase prompts planned so far, so
codebase prompts spread over the graph rather than all landing on `http:Client`.

**What the writer sees.** It gets a project card built from metadata: name, repo description,
Ballerina version, direct imports, size and whether it has tests. It never sees code, so the
writer is told to describe the change in terms a developer would use ("my claims service",
"the order client"), never to invent file names, function names or code from the project, and
never to claim the project already uses a specific API (it only knows the imports). The reviewer
rejects prompts that do.

### Outdated, legacy and incomplete projects

The planner does **not** upgrade or repair projects. The harness does that, because it is the
only place that has the code and `bal`.

| Category | Count | Use |
|---|---|---|
| `complete_outdated` | 6,052 | eligible. Outdated entries get `upgrade` prompts (two in three) or `explain` prompts ("move this project from 2201.8 to the current Swan Lake and fix what breaks"). The harness does the upgrade as the answer, and the verified upgrade is a training sample. If the projects were upgraded now, these migration tasks would be lost. |
| `legacy` (0.x / 1.x / Swan Lake previews) | 1,150 | not eligible. Porting 1.x code is a rewrite in a language that has changed a lot, and the teacher's 1.x knowledge is not reliable. It could be a small, separate `migrate_legacy` task later, run only after an answer-side pilot shows the teacher can do it. |
| `incomplete` | 516 | not eligible. There is no complete project to work with: a `Ballerina.toml` that does not parse, no `.bal` files, or code with no package. |

## Writing and review

| Step | Single | Multi-item kinds | Codebase |
|---|---|---|---|
| Grounding | item sources, Central symbols, FTS5 | each item grounded, budget split between items | same as the items, plus the project card |
| Writer (`QUESTION_GEN_MODEL`) | `prompt_writer` | `prompt_writer_multi`: all items, the edge and how they connect | `prompt_writer_codebase`: items, task, project card |
| Filter | too short, mentions its sources, near-duplicate, eval overlap | same | same |
| Reviewer (`ANSWER_GEN_MODEL`, other family) | `prompt_reviewer` v2 | same template: every listed item must be needed | same template: the project card is shown, and invented project details fail `clear` |

A prompt is accepted only if the verdict is accept and every score is at least `min_score`.
Rejected slots stay open for up to `max_rounds` writer calls.

## Storage

The SQLite `prompts` table is the working store. It is what makes resume, gap-fill and status
possible. New columns: `kind`, `unit_id`, `context` (JSON: the project pointer and task).
`generate-prompts` exports `data/prompts/<set>/`:

| File | Contents |
|---|---|
| `accepted.jsonl` | the hand-off to the answer harness, one prompt per line |
| `rejected.jsonl` | rejected, duplicate and eval-overlap prompts with their reasons, for tuning |
| `coverage.json` | per kind, per node and per item: planned, accepted and still missing; plus pool coverage (eligible entries, entries with an accepted prompt, and what each rule excluded) |
| `manifest.json` | graph version and hash, pool collection date and hash, models, the prompts config, counts |

One line of `accepted.jsonl`:

```json
{"id": "p812", "set": "pilot", "kind": "codebase", "unit": "entry:gh:acme/claims:adjudication:0",
 "task_type": "write_code", "difficulty": "intermediate", "context_mode": "codebase",
 "prompt": "In our adjudication service, calls to the pricing API sometimes hang ...",
 "ref": "lib.http#client_retry", "covers": ["lib.http#client_retry", "lib.http#client_timeout"],
 "node": "lib.http", "edge": null,
 "context": {"task": "extend", "entry_id": "gh:acme/claims:adjudication", "repo": "acme/claims",
             "path": "adjudication", "ref": "main", "url": "https://github.com/acme/claims/tree/main/adjudication",
             "ballerina_version": "2201.13.4", "licence": "Apache-2.0"},
 "grounding_urls": ["..."], "symbols": ["http:RetryConfig"],
 "review": {"on_item": 5, "answerable": 4, "clear": 5, "realistic": 5, "task_fit": 4, "verdict": "accept"},
 "status": "accepted", "round": 1, "writer_model": "qwen/...", "reviewer_model": "deepseek/..."}
```

For a codebase prompt, the code itself is not in the record. The harness fetches `repo@ref:path`
and packs it the same way for answering and for training.

## Configuration

All of it is in `config/pipeline.yaml` under `prompts:` (defaults in `PromptsCfg`):

```yaml
prompts:
  budgets: {core: 10, important: 6, long_tail: 3}     # single prompts per item (full run: 4/2/1)
  kinds:                                                # units per node / edge / topic, by priority
    same_node:    {units: {core: 3, important: 2, long_tail: 1}, size: 3, tasks: {...}}
    linked:       {units: {core: 2, important: 1, long_tail: 1}, size: 3, rels: [uses, implements]}
    prerequisite: {units: {core: 1, important: 1}, size: 2, rels: [requires]}
    comparison:   {units: {core: 2, important: 1, long_tail: 1}, size: 2, rels: [alternative_to, related]}
    scenario:     {units: {core: 4, important: 3, long_tail: 2}, size: 4}
  codebase:
    enabled: true
    per_entry: 1
    max_entries: 150                 # pilot; 0 = every eligible entry
    max_per_repo: 3
    categories: [complete_current, complete_outdated]
    entry_kinds: [package, example, test_package]
    allow_unknown_licence: false
    current_tasks: [extend, add_feature, add_tests, extend, explain]
    outdated_tasks: [upgrade, explain, upgrade]
    upgrade_items: [tool.dependencies_toml#distribution_upgrade, ...]
    test_items: [lib.test, tool.bal_test#run_all, ...]
```

Run `plan-prompts` to see the plan by node, by kind and for the pool before spending anything.

### Plan sizes

| Kind | Pilot (HTTP cluster, budgets 10/6/3) | Full run (all nodes, budgets 4/2/1) |
|---|---|---|
| single | 884 | 6,818 |
| same_node | 20 | 432 |
| linked | 21 | 1,707 |
| prerequisite | 3 | 98 |
| comparison | 3 | 77 |
| scenario | 4 | 43 |
| codebase | 150 (`max_entries`) | 926 (3,671 with unknown licences) |
| **total** | **1,085** | **10,101** (12,846) |
| graph items covered | 137 | 3,231 (all) |

`comparison` stays small because the graph has only 4 `alternative_to` edges; adding more to the
graph is the way to get more of them.

## Steps

| Step | Work | State |
|---|---|---|
| 1 | Pool as real JSONL; direct imports per entry (`dependencies.direct`) | done |
| 2 | One prompt model (`QUESTION_GEN_MODEL`) and one answer model (`ANSWER_GEN_MODEL`, also the prompt reviewer) | done |
| 3 | Planner: kinds from graph edges, codebase units from the pool, coverage | done (code + tests) |
| 4 | Writer and reviewer templates for multi-item and codebase prompts; record fields; `manifest.json` | done (code + tests) |
| 5 | Pilot: `generate-prompts` on the HTTP cluster (1,085 prompts); read 100 by kind; tune templates and budgets | to run |
| 6 | Full run (`nodes: []`) and gap-fill rounds until every item is at budget or listed as a gap | to run |
| 7 | Answer harness: fetch the code for codebase prompts, answer, verify | later |
