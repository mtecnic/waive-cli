"""Nothing the session does while it gets ready may hold a prompt or the exit.

Field report (0.5.0): a fresh `waive tui` in a large folder never answered its first
prompt, and quitting then hung in `concurrent.futures`' exit join until a third ctrl+c.
The first turn awaited the whole warm-up -- model checks, the repo map, and the
prefix-cache prewarm -- with no limit. The repo map's fallback walked every file under
`node_modules` and `.venv` before filtering, on a pool thread the exit then joined.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from ramp.agent import loop as loop_module
from ramp.context import repomap
from ramp.session import events as ev
from tests.scripted import ScriptedProvider, text_turn, until
from tests.test_startup_warm import _open


class TestAPromptIsNeverHeld:
    async def test_by_a_prewarm_that_never_answers(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The prewarm is an optimisation: a busy or stuck server must not hold the
        first prompt behind it. It is cancelled, and the turn sends its own request."""
        store, build, _workspace = harness
        provider = ScriptedProvider(text_turn("answer"))
        loop = build(provider, prewarm="on")
        warming = asyncio.Event()
        never = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and b'"max_tokens": 1' in request.content.replace(b'"max_tokens":1', b'"max_tokens": 1'):
                warming.set()
                await never.wait()
            return provider.handler(request)

        loop.providers._endpoints["test"]._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        actor, seen = await _open(store, loop)
        loop.warm_up(actor)
        await asyncio.wait_for(warming.wait(), 5)

        await actor.prompt("hi")
        await until(lambda: any(isinstance(e, ev.TurnComplete) for e in seen), timeout=5)
        assert len(provider.requests) == 1
        assert loop._prewarm_task is not None
        await until(lambda: loop._prewarm_task.done(), timeout=2)  # type: ignore[union-attr]
        assert loop._prewarm_task.cancelled(), "the stuck prewarm was left holding a slot"
        await actor.stop()

    async def test_by_a_project_read_that_never_finishes(self, harness, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Past the deadline the turn goes ahead without the repo map, and says why."""
        store, build, _workspace = harness
        monkeypatch.setattr(loop_module, "READY_DEADLINE", 0.3)
        never = asyncio.Event()

        async def stuck(*_a: object) -> str:
            await never.wait()
            return ""

        monkeypatch.setattr("ramp.context.builder.run_detached", stuck)
        provider = ScriptedProvider(text_turn("answer"))
        loop = build(provider)
        loop.context_builder.repo_map_budget = 4000  # the harness leaves the map off
        actor, seen = await _open(store, loop)
        loop.warm_up(actor)

        await actor.prompt("hi")
        await until(lambda: any(isinstance(e, ev.TurnComplete) for e in seen), timeout=5)
        assert len(provider.requests) == 1
        notes = [e.text for e in seen if isinstance(e, ev.StatusEvent)]
        assert any("reading the project" in n for n in notes), notes
        await actor.stop()


class TestTheRepoMapIsBounded:
    def _tree(self, root: Path) -> None:
        (root / "app").mkdir(parents=True)
        (root / "app" / "main.py").write_text("def main():\n    pass\n")
        for heavy in ("node_modules/pkg", ".venv/lib", "proj/node_modules/dep", "proj/.hidden"):
            (root / heavy).mkdir(parents=True)
            for i in range(5):
                (root / heavy / f"f{i}.js").write_text("export function f() {}\n")

    def test_pruned_folders_are_never_entered(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self._tree(tmp_path)
        entered: list[str] = []
        real = os.walk

        def counting(*args, **kwargs):  # type: ignore[no-untyped-def]
            for dirpath, dirnames, filenames in real(*args, **kwargs):
                entered.append(dirpath)
                yield dirpath, dirnames, filenames

        monkeypatch.setattr(repomap, "_git", lambda *_a: None)  # as in a folder without git
        monkeypatch.setattr(repomap.os, "walk", counting)
        files = repomap.source_files(tmp_path)
        assert [p.relative_to(tmp_path).as_posix() for p in files] == ["app/main.py"]
        assert entered, "the walk never ran"
        assert not [d for d in entered if "node_modules" in d or ".venv" in d or ".hidden" in d]

    def test_a_visit_cap_and_a_time_budget_give_a_partial_map(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(repomap, "_git", lambda *_a: None)
        for i in range(30):
            (tmp_path / f"m{i:02}.py").write_text(f"def f{i}():\n    pass\n")
        monkeypatch.setattr(repomap, "MAX_VISITS", 10)
        assert len(repomap.source_files(tmp_path)) <= 10
        monkeypatch.setattr(repomap, "MAX_VISITS", 10_000)
        started = time.monotonic()
        partial = repomap.build_map(tmp_path, 4000, seconds=0.0)
        assert time.monotonic() - started < 2
        assert partial.count("def f") < 30, "a spent budget still read every file"


class TestTheExitIsNeverHeld:
    def test_a_stuck_thread_does_not_hold_the_process(self, tmp_path: Path) -> None:
        """The shape of the report: a pool thread blocked in work asyncio cannot cancel
        (a walk, a DNS lookup). The process exits instead of joining it forever."""
        script = tmp_path / "stuck.py"
        script.write_text(
            "import asyncio, sys, time\n"
            "from ramp.cli import main as cli\n"
            "async def stuck():\n"
            "    asyncio.get_running_loop().run_in_executor(None, time.sleep, 600)\n"
            "    await asyncio.sleep(0.1)\n"
            "@cli.app.command('stuck-test')\n"
            "def stuck_test():\n"
            "    cli._run(stuck())\n"
            "    print('finished')\n"
            "sys.argv = ['waive', 'stuck-test']\n"
            "cli.entry()\n"
        )
        started = time.monotonic()
        done = subprocess.run(
            [sys.executable, str(script)], capture_output=True, text=True, timeout=60,
            env={**os.environ, "HOME": str(tmp_path)},
        )
        assert time.monotonic() - started < 20, "the exit waited for the stuck thread"
        assert done.returncode == 0, done.stderr
        assert "finished" in done.stdout, "output after the loop was lost"
