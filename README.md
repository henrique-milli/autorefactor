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
the returned `job_id`. Each response tells it what to do next.

| Phase | Agent action |
| --- | --- |
| `analyzing` | Poll with the job ID. |
| `plan` or `describe` | Check the local evidence and return the requested JSON as `result` with `item_id`. |
| `edit` | Apply a focused change locally, test it, and return `item_id`, `outcome` and `notes`. |
| `finished` | Run the suite, summarize results and leave outstanding decisions for optional review. |

The server checks for changes to the target files or tests before accepting `done`.
Use `blocked` or `skipped` for work that cannot proceed. Only completed prerequisites
unlock dependent changes. Independent work continues.

The stdio client automatically uploads the working tree, including uncommitted changes.
Polling and planning use the server snapshot. Edits stay in the local checkout and flow
one way to the server for verification. Omit `AUTOREFACTOR_REMOTE_URL` to run in-process.

Calling `refactor` again resumes a fresh queue, including items approved in the UI.
Use `refresh=true` to rescan. For analysis only, use `analyze`, `get_progress` and `get_report`.

**Upgrading** — Restart the stdio client and server together. The former sync, enrichment,
confirmation and marking tools have been replaced by this loop. The CLI, UI and MCP server
now share `queue/changesets.json`. Rescan any run that only has the older queue format.

## Providers

For semantic analysis, configure an OpenAI-compatible provider in Settings or use `AUTOREFACTOR_API_KEY`. Source snippets are sent to the configured provider for embeddings and HTTP chat.

For local embeddings, run Ollama and select **Local agent** in Settings. This uses the host agent for planning and Ollama for embeddings. Set `AUTOREFACTOR_OLLAMA_BASE_URL=http://127.0.0.1:11434/v1` when Ollama runs on the host.

The main settings are `chat_backend` (`agent`, `http`, `none`), `embed_backend` (`local`, `http`, `none`), and `describe_mode` (`raw`, `describe`). Outside the image, defaults use cloud HTTP providers and require a key. `--skip-llm` uses synthetic providers for testing; use `--offline` for a real scan without provider calls.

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
