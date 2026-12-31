# Balforge

Balforge (Ballerina + forge) is a set of AI agents that build checked prompt-answer pairs for a Ballerina coding model. It runs on your computer
with your own OpenRouter key, and an OpenAI key if you have one, on [One Code](https://github.com/IsuruMaduranga/one-code) 0.10.0.

## Set up

You need Node.js 22.19 or later, Ballerina 2201.14.1 and this project's Python environment
([README, step 2](../README.md#2-create-a-virtual-environment-and-install)). The tools also read
`data/pipeline.db` (the saved documentation), so run the pipeline's scrape, clean and chunk steps first.

```bash
npm ci --prefix harness --ignore-scripts
```

Open it from the project folder. No key is needed to open it:

```bash
./balforge
```

**Add your key:** type `/login openrouter`, choose **Sign in with an API key** and paste a key from
<https://openrouter.ai/keys>. (**Sign in with OpenRouter** opens your browser and makes a key for you.)
The key shows on your screen while you paste it, and is then saved in `harness/.state/`, which Git ignores
and the agents can't read. Never paste it as a normal message: messages go to the model. `/logout` removes it.

**Add an OpenAI key too (optional):** type `/login openai`, choose **Sign in with an API key**, the second option,
and paste a key from <https://platform.openai.com/api-keys>. A ChatGPT sign-in doesn't work here. The default model and
dataset work still need the OpenRouter key.

**Pick a model:** type `/model`. The default is Claude Opus 5.5, for chat, research and reports. Your choice is kept for the next start.
Dataset work always runs on the teacher, DeepSeek V4.1 Flash 1017: `/build-topic` and `/answer-prompts` switch to it by themselves.

Keys in `.env` (`OPENROUTER_API_KEY`, `OPENAI_API_KEY`) also work, and `/login` takes priority over them. The `sftgen` commands
read only `.env`.

`./balforge check` checks the setup without calling a model.

## Use

```bash
./balforge
```

A session stops at $5, and all sessions together at $10. Change both in `config.json` (`session_usd`, `total_usd`), or the
session limit for one run with `./balforge --budget 8`. A change counts from the next start.

Then ask for a topic: `/build-topic concept.maps 5`. Leave the topic out to see the biggest gaps.
It writes prompts from the knowledge graph and, about one in four, about real GitHub projects in the codebase pool. Without a number it writes 30.
If you have already chatted with a chat-only model, such as Claude or GPT, type `/new` first.
The harness shows a plan and waits for your yes. To go on with the last session, add `--continue`.

### Answer existing prompts

`/answer-prompts lib.test 5` answers the next 5 prompts (30 without a number) of `data/answers/lib.test.input.jsonl` that have no answer in
`data/`. Name prompts to choose them: `/answer-prompts lib.test:0044 lib.test:0206`. Without a topic it shows how many are waiting.

- Unfinished prompts from last time come first. The files in `data/` are only read.
- Tests in an answer are run in the sandbox: no internet, and writes only to a temporary folder.
- For a prompt about a GitHub project, your yes to the plan also covers downloading that project. It is kept in
  `harness/data/projects/` and built unchanged first. If it is gone, too large or doesn't build, the prompt becomes
  `blocked` and is not answered. Otherwise the answer's files and new tests are checked on a copy.
- Packages and Java libraries a project needs are downloaded by a small package that has only its import lines and versions.

### Agents, saving and permission

- **Agents:** 6 to 12 work at once, with up to 10 prompts each. At most 4 Ballerina builds run together, because each needs much memory, and tests run one at a time, because they often use the same port.
- **Saving:** when a batch is finished, Balforge asks and then adds the ready pairs to `data/hf/ballerina-sft/data/` and
  `data/hf/ballerina-sft-prompts/data/`. A pair is ready when its code builds, or it has no code, and its review found no mistake. Existing lines
  never change, and a pair is added only once. Update the numbers in the dataset READMEs and upload yourself. A new topic also needs its own entry in their `configs`.
- **Permission:** you are asked before the agents run a shell command, change a file, download a page, export export or save to `data/hf`.
  They run test programs with `run_code`, in a sandbox without internet, and are not stopped to ask.
- **Files:** ask Balforge to read, write, copy, move or delete anything in the project folder. It asks before each change. It is told to move
  deleted files to `harness/work/deleted/` unless you say "permanently", because `data/` is not in Git. Locked: `.env`, `.git`, `.venv`, `balforge`,
  and in `harness/` the program, limits and records.
- **Projects:** only projects with a known open licence are used. Each is downloaded to `harness/data/projects/` and must build unchanged,
  except an old one for an `upgrade`, whose answer must build on the current version.

For a separate copy instead, ask for an export: it goes to `harness/data/exports/`, in a new folder each time ([format](#export-format)).

## How it works

| Part | What it does |
|---|---|
| `src/gateway.mjs` | The only way to a model. Allows the models in `config.json` on their set hosts, sends each service only its own key, stops at the spending limit, records every call |
| `src/brand.mjs` | Balforge's name and logo (its green themes are in `src/setup.mjs`; `/settings` changes the theme) |
| `src/session.mjs` | The message when there is no key; the switch to the teacher for dataset work |
| `src/setup.mjs` | Writes One Code's permissions, sandbox and model settings on every start |
| `tools/server.py`, `tools/store.py` | The dataset tools: find topics, search documentation, load existing prompts, save results |
| `tools/checker.py` | Compiles answers, runs their tests in the sandbox, downloads and checks GitHub projects |
| `agents/`, `commands/`, `AGENTS.md` | The writer and reviewer agents, `/build-topic`, `/answer-prompts`, and the rules they follow |
| `config.json` | Approved models, limits and thinking level |

A pair moves through: prompt saved → answer compiled → claims reviewed → ready. The code decides each
step: an answer that doesn't compile, or with one false or unproven claim, goes back for repair.

`harness/data/` holds results, `harness/.state/` settings and the cost ledger, and `harness/work/` the
agents' scratch files. None of them is in Git.

## Export format

An export holds ready pairs only, one JSONL file per topic, with one record per line:

```
harness/data/exports/<date-time>/
├── ballerina-sft/<topic>.jsonl            prompt-answer pairs, for the ballerina-sft dataset
├── ballerina-sft-prompts/<topic>.jsonl    the same pairs' prompts, for the ballerina-sft-prompts dataset
└── details/<topic>.jsonl                  for your records; don't upload it
```

The first two have the same fields, order and types as the published datasets, so new files load together with
the old ones. `harness/test` checks this against the files in `data/hf/`. Nothing is uploaded for you.

**A pair** (`ballerina-sft`):

```json
{
  "id": "concept.maps:h0001",
  "messages": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}],
  "task_type": "write_code", "difficulty": "beginner", "kind": "single",
  "node": "concept.maps", "covers": ["concept.maps#map_type"],
  "codebase": null, "context_files": [],
  "verification": {"status": "build_ok", "bal_version": "2201.14.1", "fresh_answers": 1, "error": null},
  "teacher": {"model": "deepseek/deepseek-v4.1-flash-1017", "thinking": "medium", "harness": "balforge"},
  "prompt_graph_version": "0.2+5e5e2f5290fb"
}
```

**A prompt** (`ballerina-sft-prompts`):

```json
{
  "id": "concept.maps:h0001", "prompt": "...",
  "task_type": "write_code", "difficulty": "beginner", "kind": "single",
  "node": "concept.maps", "covers": ["concept.maps#map_type"], "edge": null,
  "context_mode": "standalone", "codebase": null,
  "grounding_urls": ["https://ballerina.io/spec/lang/2024R1/"],
  "unit": "balforge:concept.maps:h0001", "status": "draft", "graph_version": "0.2+5e5e2f5290fb"
}
```

| Field | Value |
|---|---|
| `id` | Topic and number, the same in all three files. The `h` keeps it apart from the published ids |
| `task_type` | `write_code`, `use_api`, `explain`, `fix_code` or `design` |
| `difficulty` | `beginner`, `intermediate` or `advanced` |
| `kind` | `single` (one item), `same_node` (several items of the topic), `linked` (also items of another topic) or `codebase` (about a GitHub project) |
| `edge` | For `linked`: the graph's link between the two topics, if it has one |
| `codebase`, `context_files`, `context_mode` | For a prompt about a project: the project and task, the files the answer's writer read, and `codebase`. Otherwise empty and `standalone` |
| `verification.status` | `build_ok` (the code compiles and its tests pass) or `no_code` (the answer has none) |
| `verification.fresh_answers` | Always 1: Balforge repairs an answer instead of starting again. `details` has the attempts |
| `grounding_urls` | The web addresses of the saved sources |
| `prompt_graph_version`, `graph_version` | The knowledge graph at the time of the export |

An answer to an existing prompt keeps the prompt's id, such as `lib.test:0044`, its `kind` and its graph version. It is written only to
`ballerina-sft/`, because the prompt is already published.

`details` has the `sources` as saved, `attempts`, `claims_checked`, and the model, host and thinking level that wrote
each prompt (`prompt_models`) and answer (`answer_models`).

## Models

| In `/model` | Chat, research, reports | Save dataset pairs |
|---|---|---|
| Claude Opus 5.5 (default): "chat only" | Yes | No |
| GPT-6.3 Astra, GPT-6.2 Sol, GPT-6 Luna: "chat only" | Yes | No |
| DeepSeek V4.1 Flash 1017 (teacher), DeepSeek V4.1 Flash 1214, DeepSeek V4 Pro, GLM 5.3 Flash | Yes | Yes |
| Qwen4 Max, Qwen3.8 Flash, GLM 5.4, Kimi K3.1 Pro, Kimi K3.2 Flash: "chat only" | Yes | No |

The GPT models are listed twice, and `/model` shows the service next to each name:

| In `/model` | Service | Key it uses |
|---|---|---|
| `gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6-luna` | `openai` | OpenAI |
| `openai/gpt-6.3-astra`, `openai/gpt-6.2-sol`, `openai/gpt-6-luna` | `openrouter` | OpenRouter |

Both have the same limits. At OpenAI itself, Balforge asks for replies not to be stored, keeps OpenAI's paid tools
and faster, dearer tiers off, and works out the cost from the tokens, because OpenAI doesn't report it.

The pairs train another model, so the terms must allow that:

- **1214 and V4 Pro** run on DeepSeek's own host, whose
  [terms](https://cdn.deepseek.com/policies/en-US/deepseek-terms-of-use.html) (4.2) allow it by name.
- **1017**, the teacher, is no longer hosted by DeepSeek. It runs on Hyperbolic at fp8. The model's
  [MIT licence](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017/blob/main/LICENSE) allows it, and
  [Hyperbolic](https://hyperbolic.ai/terms) claims no ownership of outputs.
- **GLM 5.3 Flash** also has an [MIT licence](https://huggingface.co/zai-org/GLM-5.3-Flash/blob/main/LICENSE) and
  runs on Hyperbolic, not on Z.ai.

The makers of the other models restrict it on their own services, checked on 2026-12-30:
[Anthropic](https://www.anthropic.com/legal/commercial-terms) (Claude, D.4) for training competing AI models,
[OpenAI](https://openai.com/policies/services-agreement/) (GPT) for developing models that compete with its own,
[Alibaba Cloud](https://www.alibabacloud.com/help/en/legal/latest/alibaba-cloud-international-website-product-terms-of-service-v-3-8-0) (Qwen) and
[Moonshot AI](https://platform.kimi.ai/docs/agreement/modeluse) (Kimi) for competing products or models,
[Z.ai](https://docs.z.ai/legal-agreement/terms-of-use) (GLM) for external models in general.

The gateway records which model wrote each text sent to a save tool. A prompt, answer or review written by a
chat-only model is refused, and so is one with no recorded author. A chat-only model also can't start the
dataset agents.

To add a model, edit `config.json`: its host, a link to its terms, and its highest price in
`max_price_per_million`, which the spending limit is worked out from. Set `dataset` to `true` only if the terms
of that host allow training other models.
`direct` offers an OpenAI model at OpenAI itself too: its name there and its input price. The highest price covers cache writes.

## Limits to know about

- Compiling and an agent's review don't prove an answer is right. Read a sample yourself.
- The reviewer is a separate agent on the same model. The tools don't check which agent sent a review.
- The author check covers the text that is saved, not where its ideas came from. Don't paste text from Claude, GPT or another chat-only model into dataset work.
- Some chat models cost far more than the teacher. Each call must fit in what is left of the session limit at its
  highest possible price, so GPT-6.3 Astra may stop after a few replies when little of the limit is left. Start with a higher `--budget` for it.

  | Per million tokens | Input | Output |
  |---|---|---|
  | GPT-6.3 Astra | $8 | $40 |
  | Claude Opus 5.5 | $4 | $20 |
  | GPT-6.2 Sol | $2 | $10 |
  | GPT-6 Luna | $0.10 | $0.50 |
  | Teacher | $0.07 | $0.28 |

- GPT chats are kept under 272,000 tokens, because OpenAI doubles its input price above that.
- For a GitHub project, only the tests an answer adds are run, because the project's own may need a database or the internet.
- `/login` lists other providers too, but only OpenRouter and OpenAI work: calls to the others stop at the gateway.
- The sandbox works on macOS and Linux. On Windows, shell commands are refused.
- Overlap with the evaluation set is not checked yet.

## Test

```bash
npm test --prefix harness
```
```bash
.venv/bin/python -m pytest harness/test
```
