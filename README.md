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

## Use the report UI and MCP

The UI requires Node.js 20+.

```bash
# Terminal 1: engine and API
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

The local process syncs the editor workspace, including uncommitted files, to the engine. Pass an explicit workspace path when targeting a different folder. Omit `AUTOREFACTOR_REMOTE_URL` to run in-process.

Ask the agent to analyze the workspace, review the report, enrich the proposed changes, and work through the approved queue. The UI also supports Approve/Skip decisions. Starting the UI alone does not start analysis.

## Providers

For semantic analysis, configure an OpenAI-compatible provider in Settings or use `AUTOREFACTOR_API_KEY`. Source snippets are sent to the configured provider for embeddings and HTTP chat.

For local embeddings, run Ollama and select **Local agent** in Settings. This uses the host agent for planning and Ollama for embeddings. Set `AUTOREFACTOR_OLLAMA_BASE_URL=http://127.0.0.1:11434/v1` when Ollama runs on the host.

The main settings are `chat_backend` (`agent`, `http`, `none`), `embed_backend` (`local`, `http`, `none`), and `describe_mode` (`raw`, `describe`). Defaults use cloud HTTP providers and require a key. `--skip-llm` uses synthetic providers for testing; use `--offline` for a real scan without provider calls.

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
