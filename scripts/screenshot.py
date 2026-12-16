"""Render docs/screenshot.svg: a real Waive TUI session, drawn by the app itself.

A scripted model drives the real tools against a small project with a real bug: it
reads the file, patches it and runs the tests, and Waive renders what it renders. Run it
after a change to the TUI and commit the result; `tests/test_screenshot.py` fails when
the image no longer matches what the app draws (the wordmark, the status bar's names).

    uv run python scripts/screenshot.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshot.svg"
SIZE = (118, 45)

CALC = '''def mean(values):
    """The arithmetic mean of ``values``."""
    return sum(values) / len(values) + 1
'''
TEST = """from calc import mean


def test_mean():
    assert mean([2, 4, 6]) == 4
"""
PROMPT = "test_mean fails — find out why and fix it"


def _commit(work: Path) -> None:
    """A git repository, so the session can checkpoint before it edits."""
    for args in (
        ["init", "-q", "-b", "main"],
        ["add", "-A"],
        ["-c", "user.email=a@example.invalid", "-c", "user.name=A", "commit", "-qm", "init"],
    ):
        subprocess.run(["git", "-C", str(work), *args], check=True, capture_output=True)


def _answering(provider):  # type: ignore[no-untyped-def]
    """The scripted conversation, behind a model listing that names the real model."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "Qwen3.8-27B", "owned_by": "vllm", "max_model_len": 262144}]},
            )
        if request.url.path == "/metrics":
            return httpx.Response(
                200,
                text=(
                    'vllm:cache_config_info{block_size="16",kv_cache_size_tokens="2129742",'
                    'num_gpu_blocks="133108"} 1.0\n'
                ),
            )
        return provider.handler(request)

    return handler


async def render() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        # The project under a home directory, so the session line reads `~/acme`. Set
        # before Waive is imported: the skill folders under ~ are fixed at import, and
        # the image should count the packaged skills, not whatever this machine has.
        os.environ["HOME"] = str(base)
        # `pytest` as a user would type it: the interpreter running this script has it.
        os.environ["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
        from ramp.cli.runtime import Runtime
        from ramp.testing.scripted import ScriptedProvider, text_turn, tool_turn
        from ramp.tui.app import RampApp

        home, work = base / "home", base / "acme"
        home.mkdir()
        work.mkdir()
        # Two boxes, as on a real LAN: the main model on one, subagents on the other.
        (home / "config.yaml").write_text(
            "providers:\n"
            "  - name: lan\n    url: http://gpu-box.lan:8000\n"
            "  - name: lan2\n    url: http://gpu-box-2.lan:8000\n"
            "model:\n  roles:\n"
            "    main: [lan/Qwen3.8-27B]\n    subagent: [lan2/Qwen3.8-27B]\n"
            "    mechanical: [lan2/Qwen3.8-27B]\n"
            'agent:\n  prewarm: "off"\npermission:\n  mode: auto\n'
        )
        (work / "calc.py").write_text(CALC)
        (work / "test_calc.py").write_text(TEST)
        await asyncio.to_thread(_commit, work)

        provider = ScriptedProvider(
            tool_turn(
                ("c1", "read_file", {"path": "calc.py"}),
                ("c2", "read_file", {"path": "test_calc.py"}),
            ),
            tool_turn(("c3", "terminal", {"command": "pytest -q test_calc.py"})),
            tool_turn(
                (
                    "c4",
                    "patch",
                    {
                        "path": "calc.py",
                        "old_string": "    return sum(values) / len(values) + 1\n",
                        "new_string": "    return sum(values) / len(values)\n",
                    },
                )
            ),
            tool_turn(("c5", "terminal", {"command": "pytest -q test_calc.py"})),
            text_turn(
                "`mean` added 1 to every result, so `mean([2, 4, 6])` came out as **5**.\n\n"
                "- Removed the stray `+ 1` in `calc.py`\n"
                "- `test_calc.py` passes now (1 passed)\n\n"
                "The change is one line; `ctrl+u` undoes it."
            ),
        )
        runtime = await Runtime.create(workdir=work, home=home)
        transport = httpx.MockTransport(_answering(provider))
        for name in ("lan", "lan2"):
            runtime.providers._endpoints[name]._client = httpx.AsyncClient(transport=transport)
        # Discovery probes with its own client; serve it the same box.
        runtime.providers._discovery._client = httpx.AsyncClient(transport=transport)
        try:
            app = RampApp(runtime)
            async with app.run_test(size=SIZE) as pilot:
                await pilot.pause()
                app.prompt.text = PROMPT
                app.prompt.action_submit()
                for _ in range(400):
                    await pilot.pause(0.05)
                    if not app._busy and len(provider.requests) >= 5:
                        break
                await pilot.pause(0.3)
                app.save_screenshot(str(OUT))
        finally:
            await runtime.aclose()
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    asyncio.run(render())
