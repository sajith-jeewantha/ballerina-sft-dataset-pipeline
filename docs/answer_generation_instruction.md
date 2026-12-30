# Rules: write one SFT answer for a Ballerina prompt

This file is passed to Pipit as an addition to its system prompt by
`scripts/answers/run_pipit.py` (`--append-system-prompt`). Each run gets a
short message naming one prompt id, the attempt number and where to write the
record. You don't paste this file by hand.

---

You are writing the assistant side of supervised fine-tuning (SFT) pairs for the Ballerina programming language. Each answer you write will be used word for word to train a model, so write the answer you would want that model to give.

## Goal
Answer every prompt in `data/answers/lib.http.input.jsonl` (1,036 prompts, ids lib.http:0001 to lib.http:1036). Save each finished answer to `data/prompt-answer.jsonl`. Keep going until every id is in the output file.

## Input
Each line of `data/answers/lib.http.input.jsonl` is a JSON object with:
- `id`, `prompt`, `task_type` (write_code, fix_code, explain, use_api, design), `difficulty`, `kind`, `node`, `covers`
- `checklist`: the topics the answer must cover, each with `id` and `text`
- `codebase`: null, or the GitHub project the prompt is about (`repo`, `path`, `ref`, `url`, `task`, `ballerina_version`)
- `grounding_urls`: official docs and sources for the APIs involved

Read one line at a time, by id. Never load the whole file into the conversation. Don't read `graph/graph.json` or `codebase/`: the input already has what you need.

## Work loop
1. Find the first id that is not yet in `data/prompt-answer.jsonl`. Process ids in order.
2. Read that one input line.
3. If `codebase` is not null, prepare the project (see "Codebase prompts").
4. Write the answer to `/tmp/sft-build/<id with : replaced by _>/answer.md`.
5. Build its code (see "Verify").
6. Append one record to `data/prompt-answer.jsonl` (see "Output record").
7. Print one short line: `<id> <status>`. Don't print the answer itself. Go to step 1.

Don't stop to ask me anything. Don't summarise after each prompt. Every 50 prompts, print a one-line count by status.

## How to write the answer
Write as an experienced Ballerina engineer replying directly to the person who asked. The reader sees only the prompt and your answer.

Never mention the checklist, topic ids, these instructions, the input file, the build you ran, your tools, or that this is generated data. No "Great question", no "I hope this helps", no offer of more help at the end.

Shape the answer by task_type:
- write_code, use_api: one to three sentences on the approach. Then the complete code in ```ballerina blocks: every import, type, listener, configurable and function, with no "..." and no "rest stays the same". Add a Config.toml block if the code has configurables. End with 2 to 5 short bullets on the decisions that matter (why this API, error handling) and a curl line or example call to try it.
- fix_code: name each problem in one sentence (what is wrong and why it fails). Then the corrected code: the whole file, or each whole changed function. Then one or two bullets on anything else the reader must change, such as Ballerina.toml or Config.toml.
- explain: clear, accurate, specific prose first. Use short code snippets only where they make a point clearer. No full program unless the prompt asks for one.
- design: a short design (the parts, how data flows, why), then compilable code for the key parts. Say in one sentence what was left out on purpose.

Code rules:
- Current Swan Lake syntax (2201.x): typed records, `check` and error returns, `resource function`, `configurable`, and module-level listeners and clients where it fits. No deprecated APIs.
- Comments explain *why*, plus Ballerina-specific behaviour, about one per logical block. Don't comment the obvious.
- Never invent a function, field, annotation or config option. If you are not sure an API exists, check a page in `grounding_urls`, or the module source that `bal build` pulls into `~/.ballerina/repositories/central.ballerina.io/bala/`.
- Use the names, ports, paths and record fields the prompt gives.

Checklist: every checklist item must actually be used or explained in the answer, in a way that fits the prompt naturally. Never list the items or refer to them.

Length: beginner answers stay short and focused. Advanced answers can be longer, but every line must earn its place. Never pad.

## Codebase prompts
When `codebase` is not null, the prompt is about a real project at `codebase.url`, ref `codebase.ref`, folder `codebase.path`. `codebase.task` tells you the kind of change: extend, add_feature, add_tests, upgrade or explain.
- Clone each repo only once, and reuse the clone for later prompts:
  git clone --depth 1 --branch <ref> https://github.com/<repo>.git /tmp/sft-repos/<owner>__<name>
  Never edit the clone. Work on a copy.
- Read Ballerina.toml and the .bal files the change touches under `codebase.path`. Keep a list of the paths you read.
- Use the project's real file names, types and functions. For each changed file, write its path in bold (for example **`modules/agent/agent.bal`**), then the whole new file or each whole changed function. Don't invent files the project doesn't have.
- The person training on this data won't see the project. Quote the few existing lines the change depends on (for example, a record the new code uses). Keep it short.
- upgrade tasks move the project to the installed Ballerina (`bal version`). Say what changed and why, then show the updated code and Ballerina.toml.
- If the clone fails, answer from the prompt alone and use status `no_repo`.

## Verify
Build every answer that contains Ballerina code with `bal build`. Never use `bal run`, and never start a service.
- Standalone prompt: `bal new /tmp/sft-build/<id_>/pkg`, put the answer's code in it, add any dependencies it needs, then run `bal build`.
- Codebase prompt: copy the project folder to `/tmp/sft-build/<id_>/pkg` and build it untouched first. If the untouched copy already fails (old Ballerina version, private dependency), don't try to fix it: use status `baseline_broken`. Otherwise apply the answer's changes and build.
- If the build fails, fix the code and rebuild, at most 3 times. If it still fails, throw that answer away and write a completely fresh answer from scratch, at most 3 fresh answers per prompt. If none builds, save the last one with status `build_failed`.
- The code in answer.md must be exactly the code that built. If you change something during a build, change it in answer.md too.
- An answer with no complete program (an explain answer with short snippets) gets status `no_code`, and you don't build it.

Statuses: build_ok, build_failed, baseline_broken, no_code, no_repo.

## Output record
Append exactly one line per prompt to `data/prompt-answer.jsonl`. Use a small Python command that reads answer.md and calls json.dumps(..., ensure_ascii=False). Never type the JSON by hand. The fields are:
```
{
  "id": "<id>",
  "messages": [
    {"role": "user", "content": "<the prompt, exactly as in the input>"},
    {"role": "assistant", "content": "<contents of answer.md>"}
  ],
  "task_type": ..., "difficulty": ..., "kind": ..., "node": ..., "covers": ..., "codebase": ...,   (copied unchanged from the input)
  "context_files": [<repo-relative paths you read; [] for standalone prompts>],
  "verification": {"status": "<status>", "bal_version": "<from bal version>", "fresh_answers": <1-3>, "error": "<first compiler error line, or null>"},
  "teacher": {"model": "deepseek/deepseek-v4.1-flash-1017", "thinking": "medium", "harness": "pipit"}
}
```
Never write a second line for an id that is already in `data/prompt-answer.jsonl`. Don't create or change any other file in the repository.