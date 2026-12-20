# autorefactor

Autorefactor scans a workspace and produces a ranked refactoring queue for a coding agent. It supports Java, TypeScript/TSX, Python, Go, Protobuf, and SQL across one project or sibling repositories.

Analysis writes reports and queues under `~/.autorefactor/runs/`. It does not edit the source workspace. Queue scores and projected savings are estimates; review the evidence before applying changes.

## Start with a local scan

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --extra dev
uv run autorefactor analyze --workspace ~/Git/hmd --offline
```

`--offline` runs built-in sensors without API calls or embeddings and leaves planning tasks for the host agent. It selects the light profile, so external static-analysis CLIs are optional. Semantic similarity and placement checks require embeddings and are omitted.

To check extraction alone:

```bash
uv run autorefactor index --workspace ~/Git/hmd
```

Repository folders stay whole, including their monorepo packages. A parent folder such as `~/Git/hmd` discovers marked sibling projects. Git ignore rules apply to extraction and sync; generated directories and credential filenames are excluded. Uncommitted source files are included.

## Run the analysis server

The server image bundles Ruff, Semgrep, ESLint with a TypeScript parser, PMD, Node.js and Java. It defaults to host-agent planning
with embeddings disabled, so you can start without provider keys. Semgrep fetches its default
rules online. The image uses a small ESLint ruleset independent of project dependencies.
Unset `AUTOREFACTOR_ESLINT_CONFIG` to use project configuration with locally installed plugins.
Java analysis also imports existing PMD and SpotBugs reports.

```bash
docker build -t autorefactor .
docker run --rm -p 127.0.0.1:8765:8765 -v autorefactor-data:/root/.autorefactor autorefactor
```

Use one engine per active workspace. The stdio client needs the Python project installed
(`uv sync`), while analyzer runtimes stay in the container.

## Use the report UI and MCP

The UI requires Node.js 20+.

```bash
# Terminal 1: engine and API (skip when running the container)
AUTOREFACTOR_MCP_TRANSPORT=streamable-http uv run autorefactor-mcp

# Terminal 2: report UI
cd web
npm ci
AUTOREFACTOR_API_URL=http://127.0.0.1:8765 npm run dev
```

Open [Runs](http://localhost:3000/runs) to inspect reports, queues, maps, and jobs. [Settings](http://localhost:3000/settings) configures providers; it does not start analysis or provider services.

Configure your editor's stdio MCP using the absolute path to this clone's virtual environment:

```json
{
  "mcpServers": {
    "autorefactor": {
      "command": "/absolute/path/to/autorefactor/.venv/bin/python",
      "args": ["-m", "autorefactor.mcp.server"],
      "env": {
        "AUTOREFACTOR_REMOTE_URL": "http://127.0.0.1:8765",
        "AUTOREFACTOR_MCP_TRANSPORT": "stdio"
      }
    }
  }
}
```

Ask the agent to “use autorefactor to find and apply obvious refactors, then run tests.”
The agent calls `refactor(path="/absolute/project")` once, then repeats `refactor` with
the returned `job_id`. After a client restart, include the original `path` again.
The proxy binds jobs to their checkout and reuses an unchanged server snapshot,
including for explicit analysis. Each response tells the agent what to do next.
Use `get_status(workspace="/absolute/project")` to check a local checkout without uploading it.
The proxy rejects a different active project or an outdated snapshot. Omit the workspace
to inspect the server snapshot alone.

Use `analysis_start_line` and `analysis_end_line` on targets to navigate a matching
checkout. If the checkout has changed, locate the symbol again. The response lists
nearby `suggested_tests` by filename. Read them before claiming coverage.
Decline false positives with evidence, including similar adapters that deliberately
bind different behavior. Reserve approval for consequential choices and gated work.


| Phase | Agent action |
| --- | --- |
| `analyzing` | Poll with the job ID. |
| `describe` | Return the requested documentation as `result` with `item_id`. |
| `review` | Check source and tests. Return a `result` with `revision`, `checkout`, `disposition`, `reason`, and an `evidence` list of checkout-relative files. |
| `edit` | Check the supplied file hashes, edit locally, run focused tests, and return `item_id`, `revision`, `outcome`, and `notes`. Include the test command and result in `validation` for `implemented`. |
| `finished` | Run the suite, summarize results, and send any approval requests to the queue UI. |

Review dispositions are `ready`, `already_covered`, `declined`, `deferred`, `needs_approval`,
and `test_gap`. For `test_gap`, name the missing behavior in `test_behavior`. The queue
creates a test task linked to the refactor. A verified implementation or existing test can
satisfy that prerequisite. Missing coverage appears as a gap in report evidence.

The stdio client verifies the host checkout before handing out work and when the agent
submits an edit. It uploads uncommitted changes when the engine snapshot differs. Reports
keep their original analysis fingerprint. The queue checks each item's evidence before
assignment, so independent work can continue while the report is older than the checkout.

Use `refactor(refresh=true)` to rescan. The queue keeps its decision history across rescans
and explains when evidence requires another review. Restart the stdio client and server
together when upgrading.

For analysis only, use `analyze`, `get_progress` and `get_report`.

## Providers

For semantic analysis, configure an OpenAI-compatible provider in Settings or use `AUTOREFACTOR_API_KEY`. Source snippets are sent to the configured provider for embeddings and HTTP chat.

For local embeddings, run Ollama and select **Local agent** in Settings. This uses Ollama for embeddings and the host agent for queue review. Set `AUTOREFACTOR_OLLAMA_BASE_URL=http://127.0.0.1:11434/v1` when Ollama runs on the host.

The main settings are `chat_backend` (`agent`, `http`, `none`), `embed_backend` (`local`, `http`, `none`), and `describe_mode` (`raw`, `describe`). Outside the image, defaults use cloud HTTP providers and require a key. `--skip-llm` uses synthetic providers for testing; use `--offline` for a real scan without provider calls.

The embedding cache keys each distinct input by text and model, across units and views.
The first scan after upgrading repopulates this cache. Identical code and full vectors
do not count as independent signals.

Set `AUTOREFACTOR_PLANNER_ADVICE=1` with HTTP chat for source-based review of the
first 24 proposals in batches of 12. Each candidate includes up to three excerpts of
900 characters each. Advice highlights behavior to preserve, false positives and
regression scenarios. It cannot grant approval or change a queue decision.

For autonomous triage, set `AUTOREFACTOR_PLANNER_ADVICE=challenge` on the HTTP
chat engine and run `refactor(path="/absolute/project", refresh=true)`. This
replaces advisory mode. Up to 320 eligible proposals are reviewed in batches
of 16, with four requests in flight. Each request includes source excerpts
from up to three targets per proposal. The cache is scoped to the run, model,
prompt and source evidence.

The model can recommend keeping or dismissing a proposal. Dismissals remain
visible as skipped items with reasons. They expire on a rescan without challenge
mode and never override recorded user decisions. Unanswered proposals remain
available to the agent. Security findings and prerequisites stay outside this
filter. See `pipeline.challenge` in the report metrics for counts.

The host agent still reviews retained work and validates edits. A local split
gated only by its numeric score can proceed when the agent selects `ready`
and cites the target and a separate test file. Other approval rules still apply.

Configuration is stored in `~/.autorefactor/config.toml`, with workspace overrides in `.autorefactor.toml`. See [.env.example](.env.example) for environment options and [runtime backends](docs/runtime-backends.md) for details. Keep the engine and UI on localhost: neither has authentication.

## Development

```bash
uv sync --extra dev
uv run pytest
cd web
npm ci
npm run lint
npm run build
```

Full-profile static sensors require their tools on PATH. Requested tools that are missing appear as sensor errors in the report.

Beta software. [MIT license](LICENSE).
