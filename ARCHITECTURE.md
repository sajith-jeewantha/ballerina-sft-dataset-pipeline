# Ballerina SFT Data Pipeline: Architecture

This pipeline builds supervised fine-tuning datasets for **Qwen3.8-27B** on Ballerina Swan Lake
2201.14.1 (plan v2, [docs/PLAN.md](docs/PLAN.md)). A knowledge graph decides what to cover. Prompts
are written per graph item and reviewed. The teacher's answers are checked with the real `bal`
toolchain and repaired with its errors. Real projects give codebase tasks, and a held-out eval
set keeps training data clean. `sftgen assemble` turns everything into SFT, DPO and CPT data with
a dataset card. The original chunk-grounded Q&A pipeline is still there and feeds the dataset too.
Every step is tracked in one SQLite database with an HTML report.

**Balforge** (`harness/`, [section 4](#4-balforge-the-agent-harness)) is the agent harness on top: AI agents
write, compile and review pairs one topic at a time, using the sources this pipeline collects.

References: [docs/schemas.md](docs/schemas.md) (tables, columns, statuses) ·
[CHANGELOG.md](CHANGELOG.md) (what changed and why) ·
[docs/recommendations.md](docs/recommendations.md) (research behind the v2 design).

---

## 1. Principles

1. **Official sources only.** ballerina.io (learn, by-example, spec 2024R1), Ballerina Central and the
   `ballerina-platform` GitHub org. Prefer source files and JSON APIs over rendered HTML when they
   are the more faithful copy.
2. **Grounded and cited.** A question is generated from one chunk; its answer is generated from the
   question plus that same chunk, must not invent APIs, and ends with `Source: <url>`.
3. **Every record has a status.** Pages, chunks, questions, answers and runs move through explicit
   statuses with timestamps, so progress is visible and the next run knows where to start.
4. **Small runs first.** Limits in `.env` bound each run; they are printed at startup and stored on
   the run. Re-runs never repeat finished work.
5. **Verify where possible.** Answer code is compiled with the real `bal` toolchain.
6. **Simple to operate.** One CLI, one database file, one self-contained HTML report.
7. **Code decides, agents propose.** Agents supply text. Compiling, statuses, limits and permissions
   are enforced by code they can't change.

---

## 2. End-to-end data flow

```mermaid
flowchart TB
    subgraph SRC["Sources: Swan Lake 2201.14.1"]
        DOCS[("docs, spec, BBE, Central")]
        REPOS[("GitHub repos")]
        KG[/"knowledge graph"/]
        BENCH[("HumanEval, MBPP")]
    end
    subgraph COLLECT["Collect"]
        SC["scrape"]
        CR["collect-repos"]
        GS["graph sync"]
    end
    subgraph EVAL["Eval set"]
        BE["build-eval"]
        EV["eval fetch / translate / tasks"]
        FP[/"fingerprints"/]
        RUN["eval run: pass@k"]
    end
    subgraph CODE["Codebases and corpus"]
        CB["codebases build / attach"]
        CO["corpus"]
        MF["mine-fixes"]
    end
    subgraph GEN["Prompts and answers"]
        PP["plan-prompts"] --> GP["generate-prompts"] --> AP["answer-prompts"]
        QA["Q&A: generate-questions / answers / validate"]
    end
    DOCS --> SC
    REPOS --> CR
    KG --> GS
    SC --> GS
    SC --> BE
    SC --> QA
    BENCH --> EV
    BE --> FP
    EV --> FP
    EV --> RUN
    CR --> CB
    CR --> CO
    CR --> MF
    GS --> PP
    CB --> AP
    AP --> AS["assemble"]
    QA --> AS
    MF -.-> AS
    CO --> AS
    FP --> AS
    AS --> OUT[/"data/datasets/v1/: SFT, DPO, CPT, CARD.md"/]
```

The original Q&A path inside "Q&A" is: `scrape` (fetch → clean → chunk) → `generate-questions` →
`generate-answers` → `validate` → `export` / `export-sft`. Every phase reads and writes
`data/pipeline.db`; the report (`data/reports/report.html`) is rebuilt after every command, and a dated
copy of its content is kept as data in `data/reports/history/` (pick earlier ones in `report.html`; compare
any two in `data/reports/compare.html`).

---

## 3. Components

| Component | Where | Responsibility |
|---|---|---|
| Config | `shared/balpipe_common/config.py` | Typed settings: `.env` (secrets, models, limits) > `pipeline.yaml` > defaults; `BALPIPE__` overrides |
| Store | `shared/balpipe_common/db.py` | SQLite schema, inserts/updates with timestamps, `run()` context that records limits, counts, duration and outcome |
| Polite HTTP | `scraper/.../collectors/http.py`, `robots.py` | User-Agent, delay, retries, rate-limit waits, robots.txt, conditional GET, listing cache |
| Collectors | `scraper/.../collectors/` | `ballerina_io` (sitemap filter, learn + spec pages), `github` (BBE bundles, module repos), `central` (registry + docs API) |
| Fetch loop | `scraper/.../scrape.py` | Per-source limit, cached/unchanged/updated/failed decisions, failure recording |
| Clean | `sftgen/clean/extractors.py`, `stage.py` | One extractor per page shape → title + Markdown; empty and duplicate pages marked |
| Chunk | `sftgen/chunk/` | Heading-aware chunks within a token budget; code blocks never split; unchanged chunks kept on re-chunk |
| Questions | `sftgen/generate/questions.py` | Round-robin over chunks, `QUESTIONS_PER_CHUNK` each, stop at `LIMIT_GENERATING`, dedup, save each |
| Answers | `sftgen/generate/answers.py` | Question + chunk → answer with citation; `answered` / `failed` |
| LLM client | `sftgen/generate/llm.py` | OpenAI-compatible async client, rate limit, retries, disk cache, tokens + cost |
| Validate | `sftgen/validate/` | Compile answer code; `valid` / `invalid` / `not_checked`. `bal_compiler` also builds multi-file packages and compiles (or, with `answers.run_tests`, runs) tests |
| Verified answers | `sftgen/generate/responses.py`, `sftgen/validate/answer_check.py`, `prompts/prompt_answer*.yaml`, `answer_judge.yaml` | `answer-prompts`: the teacher answers each accepted prompt under the answer-format contract; checks (format, `bal` build of every block / `// file:` package, tests compiled or run, judge for prose); repairs with the real errors up to 3 attempts; `attempts`, `responses`, `preference_pairs`; `data/answers/<set>/` |
| Export | `sftgen/export/stage.py` | `dataset.jsonl` (5 fields, for review), invalid answers left out |
| SFT export | `sftgen/export/sft.py` | `data/sft/train.jsonl`, `eval.jsonl` (chat `messages`), `metadata.jsonl`; split by source page; `Source:` line removed |
| Report | `sftgen/report.py` | Terminal summary + single-file HTML report |
| Source pins | `shared/balpipe_common/lock.py`, `config/sources.lock.json` | One Swan Lake update: BBE at its release tag, module repos at a locked commit, Central packages at the newest version built for the pin |
| Knowledge graph | `shared/balpipe_common/graph.py`, `sftgen/graph/coverage.py`, `graph/graph.json` | Load and validate the graph with the pinned `ballerina_graph` package; match item sources to scraped pages and spec sections; coverage in the report |
| Repo collector | `scraper/.../repos.py`, `shared/balpipe_common/licences.py`, `dedup.py` | `collect-repos`: list groups, licence pre-gate, pin with `git ls-remote`, blobless sparse clone, LICENSE-text gate, licence register, Swan Lake classification, exact + MinHash dedup across repos |
| Eval set v2 + baselines | `sftgen/eval/benchmarks.py`, `tasks.py`, `runner.py` | `eval fetch` (HumanEval, MBPP: pinned, licence-checked), `eval translate` (teacher → Ballerina task + `bal` tests, repaired), `eval tasks` (eval-split codebase tasks, BBE prompts), `eval ecosystem` (tasks per core node), `eval run` (k samples per item per model, scored with `bal` / judge, unbiased pass@k per suite and per graph item); code executed only with `eval.run_tests` |
| Eval set | `sftgen/eval/bbe.py`, `sftgen/eval/verify.py` | `build-eval`: pin BBE at the Swan Lake tag, split 30/70 by example name, tag eval items with `node#item`, check them with `bal run` (output vs `.out`) or `bal build`, fingerprint their code, write `data/eval/<version>/` |
| Prompt planner | `sftgen/plan/planner.py` | Items in scope (`prompts.nodes`), budgets by priority, slots over task mix × the item's difficulties, open slots and gap-fill rounds |
| Retrieval | `sftgen/retrieval/fts.py`, `symbols.py`, `grounding.py` | FTS5 (BM25) over chunks; Central symbol table parsed from the API reference; per-item grounding: own sources (pages or collected repo files), symbols, node sources, FTS neighbours; eval overlaps excluded |
| Prompt writer/reviewer | `sftgen/generate/prompts.py`, `prompts/prompt_writer.yaml`, `prompt_reviewer.yaml` | `generate-prompts`: writes prompts for single items, for several linked items and for catalogue projects; filters (source references, near-duplicates, eval overlap); a model of another family scores them; `data/prompts/<set>/` |
| Raw corpus + miner | `sftgen/corpus/raw.py`, `miner.py` | `corpus`: kept Swan Lake `.bal` files from licence-safe repos, decontaminated, generated code weighted 0.3, gzipped parts + manifest + ATTRIBUTION.md, register totals; `mine-fixes`: blobless full-history clones, fix-like commits (message, size, no bots), before/after pairs, decontaminated, `fixes.jsonl` |
| Dataset assembly | `sftgen/assemble/build.py`, `card.py` | `assemble`: verified/judged prompt answers + Q&A (+ mined fixes, opt in) → decontaminate → dedup (exact, MinHash) → balance by graph item (caps by priority, round-robin over task × difficulty × context mode) → split by group → `data/datasets/<version>/` (SFT, DPO, CPT, coverage, gaps, card, manifest) |
| Project catalogue | `codebase/`, `sftgen/plan/pool.py` | Metadata of public Ballerina projects (links and commits, no code), so prompts can be about real projects ([docs/codebase_pool.md](docs/codebase_pool.md)) |
| Codebase pool | `sftgen/codebases/pool.py`, `states.py`, `attach.py`, `stage.py` | `codebases build`: candidates from collected repos, rank, base must build, tag with graph nodes and items, train/eval split; deterministic states (compile error, unfinished feature, version drift, failing test) verified with `bal`; `codebases verify`; `codebases attach`: codebase-task prompts with the project packed in (~14k tokens) |
| Decontamination | `shared/balpipe_common/decontam.py` | Flag chunks, questions and repo files that copy eval code (exact, MinHash, shingle containment) in `eval_overlap`; held-out chunks get no questions; exports leave overlaps out and re-check their files |
| Storage switch | `shared/balpipe_common/storage.py` | `LOCAL_DATA_DIR` is the working copy; with `STORAGE_BUCKET=true` it is mirrored to GCS or S3 (fsspec) with the same layout: restore a missing database, upload changed outputs after each phase, gzipped database snapshots |

### One question, end to end

```mermaid
sequenceDiagram
    participant DB as pipeline.db
    participant Q as generate-questions
    participant L as LLM (OpenRouter)
    participant A as generate-answers
    participant V as validate

    Q->>DB: next pending chunk (round-robin by source)
    Q->>L: chunk + source URL → N questions (JSON)
    L-->>Q: questions + usage/cost
    Q->>DB: save each new question (pending), chunk → questioned, llm_usage row
    A->>DB: pending question + its chunk
    A->>L: question + chunk → answer
    L-->>A: answer + usage/cost
    A->>DB: answer (not_checked), question → answered (or failed + error)
    V->>DB: answer code → bal build → valid / invalid / not_checked
```

---

## 4. Balforge, the agent harness

```mermaid
flowchart LR
    YOU["you"] <-->|plan, approve| MAIN["Balforge<br/>main agent"]
    MAIN --> PW["prompt-writer"]
    MAIN --> AW["answer-writer"]
    MAIN --> AR["answer-reviewer"]
    PW & AW & AR --> TOOLS["dataset tools<br/>search, compile, test, save"]
    TOOLS -->|read only| SRC[("graph, docs,<br/>project catalogue")]
    TOOLS --> OUT[("harness/data<br/>work in progress")]
    OUT -->|after your yes| HF[("data/hf<br/>good pairs")]
    MAIN & PW & AW & AR -.->|every model call| GW["gateway<br/>models, hosts, spending"]
    GW -.-> OR["OpenRouter<br/>the model's set host"]
    GW -.-> OA["OpenAI<br/>GPT models, chat only"]
```

| Feature | What it does | Why |
|---|---|---|
| **Agents that write and review** | Separate agents write prompts, write answers and check every claim | A writer misses its own mistakes, and an answer can compile and still say something false |
| **Real compiler checks** | Each saved answer is built with `bal` and its tests are run in a sandbox; the tools set the status, not the agent | A model's word that its code works is not evidence |
| **`/login` and `/model`** | Add an OpenRouter key, an OpenAI key or both, and pick a model inside Balforge; Claude Opus 5.5 is the default | No settings file to edit. Each key goes only to its own service, and never to a model |
| **Models by permission** | Only the teacher (DeepSeek V4.1 Flash 1017), two other DeepSeek models and GLM 5.3 Flash can write dataset pairs. `/build-topic` and `/answer-prompts` switch to the teacher. Claude, GPT and the other models are chat only: text they wrote is refused | The answers train another model, and only these come with a licence or terms that allow that |
| **Spending limits** | A session limit and a total limit, checked before each call | Agents make many calls without asking; a stuck one must not empty your balance |
| **Permissions and sandbox** | Asks before commands, edits, downloads, exports and saving to `data/hf`. It can read, write, copy, move and delete in the project folder; keys, Git and Balforge's own files stay locked | Agents read web pages and run code, and either can go wrong |
| **Topics from the knowledge graph** | `/build-topic` finds uncovered items and refuses prompts that repeat existing ones | New pairs should fill gaps, not add copies |
| **Graph prompts and project prompts** | `/build-topic` writes prompts from the graph and about real GitHub projects in the codebase pool that suit the topic (extend, add a feature, add tests, explain, upgrade) | A coding assistant must work inside existing projects, not only write new code |
| **Saves to the Hugging Face folders** | Adds new good pairs to `data/hf/`, after you say yes. Old lines never change, and nothing is uploaded | The datasets are ready to upload without copying by hand |
| **6 to 12 agents at once** | Writers and reviewers work side by side, up to 10 prompts each. They run test programs in a sandbox without asking you | Large batches finish sooner |
| **Existing prompts** | `/answer-prompts lib.test 5` answers prompts in `data/answers/` that have no answer yet. They keep their ids, and the files are only read | Prompts that are already published should be finished before new ones are written |
| **Prompts about GitHub projects** | Downloads the project, builds it unchanged, then checks the answer on a copy. A project that is gone or broken is set aside | No money goes on an answer that can't be checked |
| **Records** | Model, host, thinking level, tokens and cost of each call; sources and reviews of each pair | You can trace how any pair was made |

### How a pair becomes ready

```mermaid
stateDiagram-v2
    [*] --> needs_answer: prompt saved
    needs_answer --> needs_review: answer compiles
    needs_answer --> needs_repair: answer fails
    needs_review --> ready: every claim confirmed
    needs_review --> needs_repair: a false or unproven claim
    needs_repair --> needs_review: repaired answer compiles
    needs_answer --> blocked: its GitHub project is gone or broken
    ready --> [*]: exported when you ask
```

A prompt gets at most `max_answer_attempts` answers.

### Design choices

- **A gateway instead of an app setting.** Subagents and side calls also reach models. One local server
  that they all go through can't be skipped by any of them. Every provider's address points to it, so
  logging in to another provider can't bypass the limits either.
- **Tools in Python.** They reuse the pipeline's graph, search and compiler checks, so both ways of
  working judge an answer the same way.
- **Its own database.** Results go to `harness/data/`; `data/pipeline.db` is opened read-only, so an agent
  can't damage collected sources or earlier results.
- **One Code as the base.** It already has the chat screen, subagents, permissions and a sandbox.
  Its version is pinned.

### Known limits

The reviewer is told not to review its own work, but the code doesn't enforce it. Tests inside an answer
are compiled, not run.

---

## 5. Lineage of records

```mermaid
flowchart LR
    S[source URL / repo file / package] --> P[pages row<br/>raw_body · markdown · license]
    P --> C[chunks row<br/>heading_path · text]
    C --> Q[questions row<br/>category · difficulty]
    Q --> A[answers row<br/>validation]
    A --> D["dataset.jsonl line<br/>question · answer · source_url · category · difficulty"]
    A --> M["sft/train or eval line<br/>id · messages"]
```

A sample in `data/datasets/<version>/` traces back the same way: `metadata.jsonl` gives its
`source`, `covers` (graph items), task and verification, and the database keeps the rest.

```mermaid
flowchart LR
    I[graph_items row<br/>node#item · priority] --> PR[prompts row<br/>task · difficulty · grounding]
    CS[codebase_states row<br/>verified broken state] -.-> PR
    PR --> AT[attempts rows<br/>answer · bal checks · judge]
    AT --> RS[responses row<br/>verified · judged · failed]
    AT --> PP[preference_pairs row]
    RS --> DS["datasets/v1 sft line<br/>id · messages + metadata"]
    PP --> DP["datasets/v1 dpo line"]
```

Every Q&A dataset line can be traced back: `source_url` → `pages.url`, and the database keeps the
chunk text each answer was grounded in.

---

## 6. Where data is stored

| Path | What | Rebuildable? |
|---|---|---|
| `data/pipeline.db` | All pages (with raw cache), chunks, questions, answers, runs, LLM usage | Pages can be re-scraped; questions and answers cost money to regenerate (but see the cache) |
| `data/cache/http/` | Listing responses (sitemap, repo lists, trees, package lists), 24 h | yes |
| `data/cache/llm/` | Every model response, by hash of model + prompt + params | yes (paid) |
| `data/cache/bal/` | Compile results by code hash + Ballerina version | yes |
| `data/dataset.jsonl` | The exported dataset (review format) | yes, from the database |
| `data/sft/` | `train.jsonl`, `eval.jsonl` (chat `messages`), `metadata.jsonl` | yes, from the database |
| `data/reports/report.html` | The latest report | yes, `sftgen report` |
| `data/reports/history/` | Each command's report as data (`<date>_<time>_<command>.js`, JSON in a one-line script wrapper) and `index.json` (time, command, runs, headline numbers); shown by the picker in `report.html` and by `data/reports/compare.html` | no: each is the state at that time |
| `data/repos/` | `<owner>__<repo>@<sha12>.tar.gz` sparse snapshots of collected repos | yes, `collect-repos --refresh` |
| `data/prompts/<set>/` | `accepted.jsonl`, `rejected.jsonl`, `coverage.json` | yes, from the database |
| `data/answers/<set>/` | `sft.jsonl` (chat messages), `pairs.jsonl` (DPO), `failed.jsonl` | yes, from the database |
| `data/corpus/<version>/` | `part-*.jsonl.gz`, `manifest.json`, `ATTRIBUTION.md`, `fixes.jsonl` | yes, `corpus` / `mine-fixes` |
| `data/datasets/<version>/` | `sft/{train,eval}.jsonl`, `metadata.jsonl`, `dpo/pairs.jsonl`, `cpt/`, `coverage.csv`, `gaps.jsonl`, `CARD.md`, `card.json`, `ATTRIBUTION.md`, `manifest.json` | yes, `assemble` |
| `data/cache/mine/` | Blobless bare clones used by `mine-fixes` | yes |
| `data/codebases/` | `manifest.jsonl`, `<id>/base.tar.gz`, `<id>/states/<kind>.patch` | yes, `codebases build` |
| `harness/data/` | Balforge's records (`harness.db`) and `exports/<time>/`, in the two published datasets' formats ([fields](harness/README.md#export-format)) | no: made with paid calls |
| `harness/.state/` | Balforge's settings, chosen model and cost ledger | settings yes, the ledger no |
| `data/eval/<version>/` | `bbe.jsonl` (eval items), `decontam.jsonl` (fingerprints), `split.json` | yes, `build-eval` |
| `data/cache/bbe/`, `data/cache/bal-eval/` | BBE examples snapshot per commit; eval check results | yes |
| `data/cache/repos/` | Temporary clone folders (removed after each snapshot) | yes |
| `data/.storage/pushed.json` | Hashes of files last uploaded to each bucket | yes |

All output paths are relative to `LOCAL_DATA_DIR` (default `data/`). With `STORAGE_BUCKET=true`
the bucket holds the same files under the same paths, minus `cache/`. The database is held as
`db/pipeline-<time>.db.gz` snapshots, never as a live file. The lockfile is copied to
`sources/sources.lock.json` and the graph to `graph/<commit>/`. See the README section
*Local folder and cloud bucket*.

Tables are described in [docs/schemas.md](docs/schemas.md).

---

## 7. Repo folder structure

```
shared/balpipe_common/          config.py · db.py · graph.py · lock.py · storage.py · licences.py · dedup.py · decontam.py · ids.py · logging.py
scraper/ballerinascraper/
  ballerinascraper/
    scrape.py                   fetch loop
    repos.py                    collect-repos (licence-gated repository snapshots)
    collectors/                 base · http · robots · ballerina_io · github · central
  tests/
sft-dataset-generator/
  src/sftgen/
    cli.py                      commands
    clean/                      extractors · stage · dedup (questions)
    chunk/                      markdown_chunker · stage
    generate/                   llm · questions · answers · prompts (writer/reviewer) · responses (answer/check/repair)
    plan/                       planner (item budgets, slots, gaps)
    codebases/                  pool · states · attach · stage (build, verify)
    corpus/                     raw (corpus export) · miner (before/after fixes)
    assemble/                   build (dataset v1) · card
    retrieval/                  fts (FTS5) · symbols (Central) · grounding
    validate/                   bal_compiler (files, packages, tests) · stage · answer_check
    export/                     stage (dataset.jsonl) · sft (chat messages)
    eval/                       bbe (build-eval) · verify (bal run / build) · benchmarks · tasks · runner (pass@k)
    report.py
    prompts/                    questions.yaml · answer.yaml
  tests/
harness/                        Balforge (started with ./balforge)
  src/                          main (launcher) · brand · welcome · setup (permissions, sandbox) · gateway
  tools/                        server (dataset tools over MCP) · store (records, statuses, export) · checker (compile, tests, projects)
  agents/ · commands/ · AGENTS.md
  config.json                   approved models, limits
codebase/                       catalogue of public Ballerina projects
scripts/viewer/                 local prompt and answer viewer
config/pipeline.yaml · .env.example
```

`sftgen` depends on `ballerinascraper` (for `scrape`) and both depend on `balpipe_common`.

---

## 8. Configuration

| Where | Keys |
|---|---|
| `.env` | `OPENROUTER_API_KEY`, `LLM_BASE_URL`, `QUESTION_GEN_MODEL` (writes prompts), `ANSWER_GEN_MODEL` (teacher: writes answers, reviews prompts), `JUDGE_MODEL` (judges answers), `GITHUB_TOKEN`, `LIMIT_GENERATING`, `LIMIT_SCRAPE_PAGES`, `LIMIT_REPOS`, `QUESTIONS_PER_CHUNK`, `REQUEST_DELAY_SECONDS`, `STORAGE_BUCKET`, `STORAGE_PROVIDER`, `BUCKET_NAME`, `BUCKET_PREFIX` |
| `harness/config.json` | `limits` (session, total, output tokens, attempts), `default_model`, `writer_model` (the teacher), `thinking`, `models` (hosts, terms, highest price) |
| `config/pipeline.yaml` | `sources` (Swan Lake pin, order, sitemap filters, GitHub and Central), `crawl`, `chunk`, `repos` (groups, licence gate), `generate`, `validate`, `export`, `sft` (system prompt), `prompts` (set, nodes, budgets, task mix), `answers` (repairs, judge, `run_tests`), `codebases` (pool, states, context budget), `corpus`, `miner`, `assemble` (dataset version, prompt sets, caps, split, DPO, CPT), `eval` (BBE split, decontamination, benchmarks, baseline models), `graph`, `report`, `storage`, `logging` |

Precedence: environment > `.env` > `pipeline.yaml` > defaults. Empty `.env` values are ignored.

---

## 9. How to run

```bash
# one-time setup
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e shared -r scraper/requirements.txt -e scraper \
            -r sft-dataset-generator/requirements.txt -e sft-dataset-generator -r requirements-dev.txt
cp .env.example .env    # keys, models, limits

# collect, hold out the eval set, build the pool and corpus (no model calls)
sftgen scrape && sftgen graph sync
LIMIT_REPOS=0 sftgen collect-repos
sftgen build-eval
sftgen codebases build && sftgen codebases verify
sftgen corpus && sftgen mine-fixes

# prompts, verified answers, eval set v2 and baselines (model calls)
sftgen plan-prompts
LIMIT_GENERATING=0 sftgen generate-prompts
sftgen codebases attach
LIMIT_GENERATING=0 sftgen answer-prompts
sftgen eval fetch && sftgen eval translate && sftgen eval tasks && sftgen eval ecosystem
sftgen eval run --model base && sftgen eval run --model teacher

# the original Q&A path (optional; it feeds assemble too)
sftgen run-all          # scrape → generate-questions → generate-answers → validate → export → export-sft

# the dataset
sftgen assemble         # data/datasets/v1/ (SFT, DPO, CPT, CARD.md)

# checked pairs with agents, one topic at a time
npm ci --prefix harness --ignore-scripts && ./balforge

# any time
sftgen report && open data/reports/report.html
```

---

## 10. Re-running and resuming

| Phase | Picks up | Notes |
|---|---|---|
| scrape | pages not yet in the DB, plus failed ones | `--refresh` re-checks stored pages: unchanged by version key (no request), 304, or same hash |
| clean + chunk | pages with status `fetched` | re-chunking keeps unchanged chunks (and their questions), marks removed ones `stale` |
| generate-questions | `pending` chunks with no questions | failed calls retried up to `generate.max_chunk_attempts` |
| generate-answers | `pending` questions, up to `LIMIT_GENERATING` per run | `--retry-failed` resets failed ones |
| validate | `not_checked` answers that have code | `--recheck` re-validates all |
| collect-repos | repos not yet collected | `--refresh` re-clones; `--update-lock` re-pins |
| generate-prompts | open slots in the plan | rejected slots refilled, up to `prompts.max_rounds` writer calls per item |
| answer-prompts | accepted prompts without a response | `--retry-failed` adds another round of repairs |
| codebases build | the pool below `pool_size`, missing state kinds | up to 3 variants per kind |
| mine-fixes · eval translate | repos not yet mined · problems not yet translated | |
| assemble | the whole dataset version, rebuilt from the database | re-run after each gap-fill round |

Writes are committed per item, so an interrupted command loses at most the item in flight. A run
that raises is stored with status `failed` and its error, and shows up in the report.

---

## 11. Reliability, politeness and safety

- **Politeness:** one honest User-Agent, `REQUEST_DELAY_SECONDS` between requests per host session,
  retries with backoff and `Retry-After`, a GitHub rate-limit wait. There is no proxy or UA rotation.
- **robots.txt:** checked before every web page with an RFC 9309 matcher that merges repeated
  `User-agent: *` groups. The documented JSON APIs (`api.github.com`, `api.central.ballerina.io`)
  are used under their API terms and are exempt. Neither serves a robots.txt today (HTTP 404),
  so the exemption only saves a lookup.
- **Failures:** recorded on the page (`failed` + error) or question (`failed` + error), shown in the
  report, retried on the next run. One failure never stops a run.
- **Cost control:** `LIMIT_GENERATING` bounds each run. Every call's tokens and cost are stored
  (`llm_usage`), and cached responses cost nothing.
- **Code safety:** generated code is only compiled (`bal build --offline` first, temp dir, timeout,
  JVM heap cap, secrets stripped from the environment). Tests are type-checked as ordinary sources;
  they run only with `answers.run_tests`, `codebases.run_tests` or `eval.run_tests`, in a sandbox.
- **Licences and eval leakage:** repos pass a licence pre-gate and a LICENSE-text gate and are
  recorded in the licence register; eval fingerprints keep copies of eval items out of every export.
- **Secrets:** `SecretStr` in config, never logged, never stored in the database.

---

## 12. Extending

- **Another Balforge model:** add it to `harness/config.json` with its host, terms and highest price. Set
  `dataset` to `true` only if those terms allow training other models.
- **Another source:** write a collector that yields `Candidate`s (`collectors/base.py`), add an
  extractor in `clean/extractors.py`, and add the source name to `sources.order`.
- **More question types:** extend `CATEGORIES` in `generate/questions.py` and the prompt in
  `prompts/questions.yaml` (bump its `version`).
- **A judge pass:** add a phase that reads `answered` questions, scores them, and stores the scores
  in a new table; filter on them in `export`.
