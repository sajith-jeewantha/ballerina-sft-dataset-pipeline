# Local prompt and answer viewer

A small browser viewer for the prompt and prompt/answer JSONL files under `data/`, similar to the
conversation viewer on Hugging Face. It runs on your machine only and needs nothing beyond Python 3.

## Run

From the repository root:

```bash
python3 scripts/viewer/viewer.py --open
```

Then open <http://127.0.0.1:8765> (`--open` does this for you). Stop it with `Ctrl+C`.

| Option | Default | What it does |
|---|---|---|
| `--port N` | `8765` | Port to serve on |
| `--open` | off | Open the viewer in your default browser |

## What it shows

Files are picked from a list at the top. The viewer reads these files under `data/`:

| Pattern | Example |
|---|---|
| `hf/**/*.jsonl` | `hf/ballerina-sft/data/lib.sql.jsonl`, `hf/ballerina-sft-prompts/data/lib.io.jsonl` |
| `prompt*.jsonl` | `prompts-langlib.jsonl`, `prompt-answer-sql.jsonl` |
| `answers/*.jsonl` | `answers/lib.test.input.jsonl` |

Files with `transcripts` in the name are skipped (they are agent logs, not conversations, and very large).
Other folders such as `data/corpus/` and `data/eval/` are not listed.

Each record is shown as:

- **Conversation:** records with `messages` show the user prompt and the assistant answer. Records with only a
  `prompt` (prompt files and answer input files) show the prompt alone.
- **Tags:** node, kind, task type, difficulty, context mode and status (`verification.status` or `status`).
- **Details:** covers, edge, codebase repo link with path and ref, context files, verification (with the first
  compiler error, if any), teacher, checklist, grounding URLs, unit and graph version.
- **Markdown:** headings, lists, tables, quotes, links and code blocks. Ballerina, SQL, TOML, bash, YAML and JSON
  code is coloured, and every code block has a copy button.

## Using it

| Action | How |
|---|---|
| Change file | File list at the top left |
| Filter | The node, kind, task_type, difficulty, context_mode and status lists (shown when a file has more than one value) |
| Search | Type in the search box. All words must match the id, prompt or answer. Press `/` to jump to it, `Esc` to leave it |
| Next / previous record | `j` / `k`, the arrow keys, or the Prev and Next buttons |
| Share a record | Copy the page URL. It keeps the file and record id, e.g. `#file=hf/ballerina-sft/data/lib.sql.jsonl&id=lib.sql:0042` |

The Markdown rendering follows the same rules as Hugging Face, so it is also a quick way to spot broken answers.
For example, a closing ```` ``` ```` written on the same line as code (`}```) is not a closing fence, and the rest
of the answer shows as code.

## Files

| File | Purpose |
|---|---|
| `viewer.py` | HTTP server (standard library only). Lists files and serves them read-only |
| `index.html` | The whole viewer: layout, Markdown renderer, highlighting, filters. No CDN or external scripts |

## Safety

- Listens on `127.0.0.1` only, so other machines on the network cannot reach it.
- Read-only. It never writes to `data/`.
- Serves only `.jsonl` files inside `data/` that match the patterns above. Other paths return 404.
