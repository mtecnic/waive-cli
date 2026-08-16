# ramp

Local-first, LLM-driven CLI IDE and coding agent.

Built on the OpenAI-compatible API standard; auto-discovers local endpoints.
See `ARCH.md` for the architecture and `COMPARATIVE_ANALYSIS.md` for the research
behind it.

## Development

```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest tests/ -q          # unit tests
uv run pytest -m live            # tests that hit a real endpoint
uv run ruff check ramp/ tests/
uv run mypy ramp/
```
