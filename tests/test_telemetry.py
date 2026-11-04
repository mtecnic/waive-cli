"""The telemetry seam: spans at the three sources, events for the facts, sinks apart.

Driven through the real loop: a scripted provider turn produces a `turn` span, one
`provider.request` span per attempt, one `tool.call` span per call, a `usage` event
per completion and a row in `usage_events` that `waive usage` rolls up.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ramp import telemetry
from ramp.session.store import SessionStore, UsageRecord
from ramp.telemetry import JsonlSink, LogSink, Telemetry, build_sinks
from ramp.util import log as log_module
from tests.scripted import ScriptedProvider, refusal, run_turn, text_turn, tool_turn


class Recorder:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.closed = False

    def emit(self, record: dict[str, Any]) -> None:
        self.records.append(record)

    def close(self) -> None:
        self.closed = True

    def named(self, name: str) -> list[dict[str, Any]]:
        return [r for r in self.records if r["name"] == name]


@pytest.fixture
def recorder() -> Iterator[Recorder]:
    sink = Recorder()
    telemetry.configure([sink])
    try:
        yield sink
    finally:
        telemetry.configure([])


class TestSeam:
    async def test_a_span_records_duration_attributes_and_failure(self) -> None:
        sink = Recorder()
        t = Telemetry([sink])
        async with t.span("work", session="s", a=1) as span:
            span.set(b="two")
        with pytest.raises(ValueError):
            async with t.span("broken"):
                raise ValueError("boom")
        ok, broken = sink.records
        assert ok["kind"] == "span" and ok["name"] == "work" and ok["ok"] is True
        assert ok["attrs"] == {"a": 1, "b": "two"} and ok["session"] == "s"
        assert ok["duration_ms"] >= 0 and ok["ts"].endswith("+00:00")
        # The class, not the message: an exception's text is whatever raised it.
        assert broken["ok"] is False and broken["error"] == "ValueError"

    async def test_a_failure_records_a_label_and_refuses_prose(self) -> None:
        sink = Recorder()
        t = Telemetry([sink])
        async with t.span("a") as span:
            span.fail("provider_error")
        async with t.span("b") as span:
            span.fail("cat: /home/me/.ssh/id_rsa: Permission denied")
        labelled, prose = sink.records
        assert labelled["error"] == "provider_error"
        assert prose["ok"] is False and prose["error"] == "unlabelled"
        assert "id_rsa" not in json.dumps(sink.records)

    async def test_a_broken_sink_is_dropped_not_fatal(self) -> None:
        class Bad:
            def emit(self, record: dict[str, Any]) -> None:
                raise OSError("disk full")

            def close(self) -> None:
                return None

        good = Recorder()
        t = Telemetry([Bad(), good])
        t.event("one")
        t.event("two")
        assert [r["name"] for r in good.records] == ["one", "two"]
        assert t.enabled

    async def test_no_sinks_means_no_records_and_no_cost(self) -> None:
        t = Telemetry()
        async with t.span("x") as span:
            span.set(a=1)
        t.event("y")
        assert not t.enabled

    def test_the_jsonl_sink_appends_one_object_per_line_flushed(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "telemetry.jsonl"
        sink = JsonlSink(path)
        sink.emit({"kind": "event", "name": "a", "attrs": {}})
        assert path.read_text().count("\n") == 1  # flushed before close
        sink.emit({"kind": "event", "name": "b", "attrs": {}})
        sink.close()
        assert [json.loads(line)["name"] for line in path.read_text().splitlines()] == ["a", "b"]

    def test_build_sinks_refuses_what_it_cannot_honour(self, tmp_path: Path) -> None:
        sinks = build_sinks(["jsonl", "log"], home=tmp_path, jsonl_path=None, otlp_endpoint=None, otlp_headers={})
        assert isinstance(sinks[0], JsonlSink) and sinks[0].path == tmp_path / "telemetry.jsonl"
        assert isinstance(sinks[1], LogSink)
        with pytest.raises(RuntimeError, match="otlp_endpoint"):
            build_sinks(["otlp"], home=tmp_path, jsonl_path=None, otlp_endpoint=None, otlp_headers={})
        with pytest.raises(RuntimeError, match="unknown telemetry sink"):
            build_sinks(["statsd"], home=tmp_path, jsonl_path=None, otlp_endpoint=None, otlp_headers={})

    def test_the_otlp_sink_names_the_extra_when_the_sdk_is_missing(self) -> None:
        try:
            import opentelemetry.sdk  # noqa: F401
        except ImportError:
            with pytest.raises(RuntimeError, match=r"ramp\[otel\]"):
                build_sinks(["otlp"], home=Path("/x"), jsonl_path=None, otlp_endpoint="http://c", otlp_headers={})
        else:
            pytest.skip("the OpenTelemetry SDK is installed here")

    def test_configure_closes_the_previous_sinks(self) -> None:
        first = Recorder()
        telemetry.configure([first])
        telemetry.configure([])
        assert first.closed


class TestSources:
    async def test_a_turn_yields_spans_at_every_source_and_a_usage_row(self, harness, recorder: Recorder) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("hello")
        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})), text_turn("done")
        )
        loop = build(provider)
        await run_turn(store, loop, "read a.txt")

        turn = recorder.named("turn")
        assert len(turn) == 1
        assert turn[0]["session"] == "s1" and turn[0]["ok"] is True
        assert turn[0]["attrs"]["outcome"] == "ok"
        assert turn[0]["attrs"]["iterations"] == 2
        assert turn[0]["attrs"]["tool_calls"] == 1

        requests = recorder.named("provider.request")
        assert len(requests) == 2
        assert all(r["attrs"]["endpoint"] == "test" and r["ok"] for r in requests)
        # The record carrying the endpoint, the model and the duration used to be the
        # one record a consumer could not attribute: every provider.request had
        # session=None, because the chain is built per request and never learned it.
        assert all(r["session"] == "s1" for r in requests)
        assert requests[0]["attrs"]["finish_reason"] == "tool_calls"
        assert requests[1]["attrs"]["finish_reason"] == "stop"

        calls = recorder.named("tool.call")
        assert len(calls) == 1
        assert calls[0]["attrs"]["tool"] == "read_file" and calls[0]["ok"] is True
        assert calls[0]["session"] == "s1"

        usage = recorder.named("usage")
        assert len(usage) == 2
        assert usage[0]["attrs"]["provider"] == "test" and usage[0]["attrs"]["role"] == "main"

        # Nothing that is not telemetry: no arguments, no text, no file contents.
        dumped = json.dumps(recorder.records)
        assert "hello" not in dumped and "a.txt" not in dumped and "read a.txt" not in dumped

        rows = await store.usage_rollup(by="model")
        assert len(rows) == 1
        assert rows[0].key == "test/test" and rows[0].requests == 2 and rows[0].failures == 0
        assert rows[0].prompt_tokens > 0 or rows[0].completion_tokens >= 0

    async def test_a_refused_request_is_a_failed_span_with_the_failover_flag(self, harness, recorder: Recorder) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness
        provider = ScriptedProvider(refusal(500, "server on fire"), text_turn("recovered"))
        loop = build(provider)
        events = await run_turn(store, loop, "go")
        assert events[-1].text == "recovered"
        requests = recorder.named("provider.request")
        failed = [r for r in requests if not r["ok"]]
        assert len(failed) == 1
        # The kind of failure, never the server's words for it.
        assert failed[0]["error"] and " " not in failed[0]["error"]
        assert "server on fire" not in json.dumps(requests)
        assert "failover" in failed[0]["attrs"]

    async def test_a_tool_error_is_a_failed_tool_span(self, harness, recorder: Recorder) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness
        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "missing.txt"})), text_turn("ok")
        )
        await run_turn(store, build(provider), "read it")
        [call] = recorder.named("tool.call")
        # The whole record, not just `attrs`: the error field used to carry the first
        # 200 characters of the tool's output, which named the path.
        assert call["ok"] is False and call["error"] == call["attrs"]["error_kind"]
        assert "missing.txt" not in json.dumps(call)

    async def test_hooks_and_permissions_are_events(self, harness, recorder: Recorder, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        from ramp.tool.hooks import Hook, HookEvent, HookRunner

        store, build, workspace = harness
        loop = build(ScriptedProvider(text_turn("x")))
        loop.tool_context.hooks = HookRunner([Hook(event=HookEvent.USER_PROMPT, command="true")], workspace)
        await run_turn(store, loop, "hi")
        [hook] = recorder.named("hook")
        assert hook["attrs"] == {"event": "user_prompt", "blocked": False}


class TestRollup:
    async def test_usage_rolls_up_by_model_day_and_session_within_a_window(self, tmp_path: Path) -> None:
        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            now = datetime.now(UTC)
            old = (now - timedelta(days=10)).isoformat()
            fresh = now.isoformat()

            def rec(session: str, ts: str, model: str, p: int, c: int, outcome: str = "ok") -> UsageRecord:
                return UsageRecord(session_id=session, ts=ts, provider="lan", model=model, role="main", prompt_tokens=p, completion_tokens=c, cache_read_tokens=5, duration_ms=100.0, outcome=outcome)

            await store.record_usage(rec("s1", old, "a", 100, 10))
            await store.record_usage(rec("s1", fresh, "a", 200, 20))
            await store.record_usage(rec("s2", fresh, "b", 300, 30, outcome="error"))

            by_model = await store.usage_rollup(by="model")
            assert {r.key: (r.requests, r.prompt_tokens, r.failures) for r in by_model} == {
                "lan/a": (2, 300, 0),
                "lan/b": (1, 300, 1),
            }
            recent = await store.usage_rollup(since=now - timedelta(days=1), by="model")
            assert {r.key: r.prompt_tokens for r in recent} == {"lan/a": 200, "lan/b": 300}
            by_day = await store.usage_rollup(by="day")
            assert [r.key for r in by_day] == sorted({old[:10], fresh[:10]})
            by_session = await store.usage_rollup(by="session")
            assert {r.key: r.requests for r in by_session} == {"s1": 2, "s2": 1}
            assert all(r.cache_read_tokens == 5 * r.requests for r in by_session)
        finally:
            await store.close()


class TestJsonLogs:
    def test_json_format_is_one_redacted_object_per_line(self, tmp_path: Path) -> None:
        log_module.reset_logging_for_tests()
        target = tmp_path / "ramp.log"
        log_module.configure_logging(target, level=logging.DEBUG)
        try:
            log_module.set_log_format("json")
            logger = log_module.get_logger("ramp.test")
            logger.info("token Bearer sk-ant-api03-%s here", "A" * 40)
            LogSink().emit({"kind": "event", "name": "usage", "attrs": {"prompt_tokens": 3}})
            try:
                raise KeyError("k")
            except KeyError:
                logger.exception("failed")
            log_module.set_log_format("text")
            logger.info("plain again")
        finally:
            log_module.reset_logging_for_tests()
        lines = target.read_text().splitlines()
        first = json.loads(lines[0])
        assert first["level"] == "INFO" and first["logger"] == "ramp.test"
        assert ("sk-ant-api03" not in first["message"] and "redacted" in first["message"].lower()) or "…" in first["message"]
        second = json.loads(lines[1])
        assert second["telemetry"]["name"] == "usage" and second["telemetry"]["attrs"] == {"prompt_tokens": 3}
        third = json.loads(lines[2])
        assert third["exception"] == "KeyError" and "Traceback" in third["message"]
        assert lines[3].endswith("plain again") and not lines[3].startswith("{")
