"""Getting ready when the session opens, not on the first prompt -- and staying ready.

Field report: the first prompt of a session sat for seconds with nothing on screen.
Everything the first turn did before its first request -- the MCP wait, probing every
provider, resolving the model, building the system prompt -- depends on nothing the user
types, and ran sequentially inside that turn. These pin the new shape: it runs at
session start, in parallel where it can, the server's prompt-prefix cache is warmed, and
an idle session keeps checking its providers.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from ramp.agent.loop import AgentLoop
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from tests.scripted import ScriptedProvider, text_turn


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    from ramp.cli.runtime import Runtime

    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


#: Held so the event drains are not garbage-collected mid-test.
_drains: set[asyncio.Task[None]] = set()


async def _open(store, loop: AgentLoop) -> tuple[SessionActor, list]:  # type: ignore[no-untyped-def]
    session = await store.create_session(session_id="s1")
    actor = SessionActor(session.id, loop.run_turn)
    actor.start()
    seen: list = []

    async def drain() -> None:
        async for event in actor.events():
            seen.append(event)

    _drains.add(asyncio.create_task(drain()))
    return actor, seen


class TestWarmUp:
    async def test_the_prefix_warm_up_matches_the_first_request(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Byte-identical system prompt and tools, one token, nothing stored."""
        store, build, _workspace = harness
        provider = ScriptedProvider(text_turn("hello"))
        loop = build(provider, prewarm="on")
        actor, seen = await _open(store, loop)

        await loop.warm_up(actor)
        # The prefix warm-up runs on after the session is ready, in its own task.
        assert loop._prewarm_task is not None
        await loop._prewarm_task
        assert len(provider.prewarms) == 1 and not provider.requests
        warm = provider.prewarms[0]
        assert warm["max_tokens"] == 1
        assert await store.get_messages("s1") == [], "the warm-up was stored as conversation"

        await actor.prompt("hi")
        from tests.scripted import until

        await until(lambda: any(isinstance(e, ev.TurnComplete) for e in seen))
        first = provider.requests[0]
        assert warm["messages"][0] == first["messages"][0], "system prompt differs"
        assert warm.get("tools") == first.get("tools"), "tool schemas differ"
        assert warm.get("chat_template_kwargs") == first.get("chat_template_kwargs")

        stages = [e.stage for e in seen if isinstance(e, ev.SessionPreparing)]
        assert stages[0] == "checking models" and "warming the model" in stages
        assert stages[-1] == "", "the warm-up never said it was done"
        await actor.stop()

    async def test_preparation_runs_in_parallel_and_only_once(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness
        calls: list[str] = []

        async def slow_preflight() -> None:
            calls.append("preflight")
            await asyncio.sleep(0.3)
            return None

        loop = build(ScriptedProvider(text_turn("a"), text_turn("b")), preflight=slow_preflight)
        original = loop.context_builder.prepare

        async def slow_prepare() -> None:
            if loop.context_builder._prepared is None:
                await asyncio.sleep(0.3)
            await original()

        loop.context_builder.prepare = slow_prepare  # type: ignore[method-assign]
        actor, seen = await _open(store, loop)

        started = time.monotonic()
        await loop.warm_up(actor)
        assert time.monotonic() - started < 0.55, "preflight and the project read ran one after the other"

        from tests.scripted import until

        for prompt in ("one", "two"):
            await actor.prompt(prompt)
        await until(lambda: sum(isinstance(e, ev.TurnComplete) for e in seen) == 2)
        assert calls == ["preflight"], "the first turn redid the session's preparation"
        await actor.stop()

    async def test_a_prompt_during_warm_up_waits_only_for_the_rest(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness
        gate = asyncio.Event()

        async def held() -> None:
            await gate.wait()
            return None

        provider = ScriptedProvider(text_turn("answer"))
        loop = build(provider, preflight=held)
        actor, seen = await _open(store, loop)
        loop.warm_up(actor)
        await actor.prompt("hi")
        await asyncio.sleep(0.05)
        assert not provider.requests, "the turn went out before the session was ready"
        gate.set()
        from tests.scripted import until

        await until(lambda: any(isinstance(e, ev.TurnComplete) for e in seen))
        assert len(provider.requests) == 1
        await actor.stop()

    def test_auto_warms_local_endpoints_only(self, harness) -> None:  # type: ignore[no-untyped-def]
        from types import SimpleNamespace

        _store, build, _workspace = harness
        loop = build(ScriptedProvider())

        def resolved(url: str):  # type: ignore[no-untyped-def]
            return SimpleNamespace(endpoint=SimpleNamespace(url=url))

        loop.prewarm = "auto"
        assert loop._should_prewarm(resolved("http://192.168.1.20:8000"))
        assert not loop._should_prewarm(resolved("https://api.example.com"))
        loop.prewarm = "off"
        assert not loop._should_prewarm(resolved("http://127.0.0.1:8000"))
        loop.prewarm = "on"
        assert loop._should_prewarm(resolved("https://api.example.com"))


class TestStaleWhileRevalidate:
    async def test_a_box_seen_before_is_used_at_once_and_re_probed(self, tmp_path: Path) -> None:
        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.discovery import AutoDiscovery
        from ramp.provider.request import ModelInfo

        discovery = AutoDiscovery(tmp_path)
        url = "http://box:8000"
        stale = DiscoveryResult(address=url, healthy=True, models=[ModelInfo(id="old")], discovered_at=1.0)
        discovery.cache.store(stale)
        fresh = DiscoveryResult(address=url, healthy=True, models=[ModelInfo(id="new")], discovered_at=time.time())
        probed = asyncio.Event()

        async def probe(address: str) -> DiscoveryResult:
            await asyncio.sleep(0.05)
            probed.set()
            return fresh

        discovery._probe = probe  # type: ignore[method-assign]
        refreshed: list[DiscoveryResult] = []
        discovery.on_refresh = refreshed.append

        started = time.monotonic()
        result = await discovery.discover(url, stale_ok=True)
        assert time.monotonic() - started < 0.04, "waited on the probe"
        assert result.models[0].id == "old"
        await asyncio.wait_for(probed.wait(), 2)
        await asyncio.sleep(0.01)
        assert refreshed and refreshed[0].models[0].id == "new"
        await discovery.aclose()

    async def test_a_box_that_was_down_is_probed_in_line(self, tmp_path: Path) -> None:
        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.discovery import AutoDiscovery

        discovery = AutoDiscovery(tmp_path)
        url = "http://box:8000"
        discovery.cache.store(DiscoveryResult(address=url, healthy=False, discovered_at=1.0))
        up = DiscoveryResult(address=url, healthy=True, discovered_at=time.time())

        async def probe(address: str) -> DiscoveryResult:
            return up

        discovery._probe = probe  # type: ignore[method-assign]
        assert (await discovery.discover(url, stale_ok=True)).healthy
        await discovery.aclose()


class TestStayingReady:
    async def test_an_idle_session_hears_a_provider_go_down_once(
        self, workspace: Path, isolated_home: Path, monkeypatch  # type: ignore[no-untyped-def]
    ) -> None:
        from types import SimpleNamespace

        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            runtime.config.discovery.refresh_seconds = 0.01  # type: ignore[assignment]
            states = iter([{"lan": True}, {"lan": False}, {"lan": False}, {"lan": False}])
            last = {"lan": True}

            def health() -> dict[str, bool]:
                nonlocal last
                last = next(states, last)
                return last

            async def discover_all(**_kwargs: object) -> dict:
                return {}

            monkeypatch.setattr(runtime.providers, "health", health)
            monkeypatch.setattr(runtime.providers, "discover_all", discover_all)
            published: list = []
            rewarmed: list[str] = []

            async def publish(event: object) -> None:
                published.append(event)

            async def rewarm(session_id: str) -> None:
                rewarmed.append(session_id)

            actor = SimpleNamespace(busy=False, publish=publish, session_id="s1")
            runtime._live = (actor, SimpleNamespace(rewarm=rewarm))  # type: ignore[assignment]
            task = asyncio.create_task(runtime._keep_ready())
            await asyncio.sleep(0.15)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

            downs = [e for e in published if "stopped answering" in getattr(e, "text", "")]
            assert len(downs) == 1, [getattr(e, "text", e) for e in published]
            assert rewarmed, "the idle session's prefix was never re-warmed"

            actor.busy = True
            published.clear()
            states = iter([{"lan": True}] * 10)
            task = asyncio.create_task(runtime._keep_ready())
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not published, "it checked while a turn was running"
        finally:
            await runtime.aclose()


class TestTheScreen:
    async def test_status_says_what_it_is_getting_ready_and_working_at_once(self, runtime) -> None:  # type: ignore[no-untyped-def]
        from ramp.tui.app import RampApp

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.SessionPreparing("s", "checking models"))
            assert "checking models" in app.status.last_text
            app._begin_turn()
            assert "working" in app.status.last_text, "a sent prompt did not show as working"
            await app._render(ev.ErrorEvent(RuntimeError("boom")))
            assert "working" not in app.status.last_text
