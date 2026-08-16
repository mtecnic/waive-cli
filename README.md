# ramp

Local-first, LLM-driven CLI IDE and coding agent. Built on the OpenAI-compatible
API standard; auto-discovers local endpoints.

```bash
uv venv && uv pip install -e ".[dev]"

ramp discover 192.168.86.24:8000     # find a server and its models
ramp run "add a --verbose flag and a test for it"
ramp tui                             # interactive
```

## What it does

- **Auto-discovery** — point it at a `host:port`; it finds the server, lists models,
  reads each model's real context window, and caches the result.
- **Local or hosted** — Ollama, llama.cpp, vLLM, LM Studio and hosted APIs all travel
  the same code path.
- **Ten built-in tools** — read, write, patch, search, terminal (foreground and
  background), process control, todo, memory, session search. Plus any MCP server.
- **Git checkpoints** before the first mutating action of a turn, so any turn is
  undoable.
- **Real durability** — tool calls are recorded before they execute; an interrupted
  call is found and reported on restart.
- **Exact context accounting** via the server's `/tokenize`, not a character estimate.

## Configuration

`~/.ramp/config.yaml`, overridden by `.ramp.yaml` in a project, overridden by
`RAMP_*` environment variables.

```yaml
model:
  default: lan/unsloth--Qwen3.8-27B-NVFP4
  fallback_chain: [lan2/qwen3.6-27b]
providers:
  - name: lan
    url: http://192.168.86.24:8000
  - name: lan2
    url: http://192.168.86.30:8000
permission:
  mode: dev            # safe | dev | auto
```

## Development

```bash
uv run pytest tests/ -q       # unit + integration, hermetic
uv run pytest -m live         # against a real endpoint
uv run ruff check ramp/ tests/ scripts/ evals/
uv run mypy ramp/
uv run python scripts/deadcode.py
uv run python evals/run.py    # agent task corpus
```

See `ARCH.md` for the architecture, `COMPARATIVE_ANALYSIS.md` for the research
behind it, and `CLAUDE.md` for the invariants worth not breaking.
