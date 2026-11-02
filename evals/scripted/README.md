# Scripted evals

Each task here carries a recorded model (`script:` in its `task.yaml`), so the whole
harness -- workspace setup, the agent loop, tool execution, permissions, the sandbox and
the on-disk check -- runs end to end with no model:

    uv run python evals/run.py --tasks-dir evals/scripted --only-dir --scripted

CI runs this on every push. It proves the harness, not a model; a real model's numbers
come from `evals/run.py` against your own server.
