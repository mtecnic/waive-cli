"""Phase 2 reliability: what a local model or a crashing harness used to cost a turn."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ramp.agent.loop import AgentLoop
from ramp.provider.stream import ToolCall, _calls_in_text, _loads_lenient, _repair_json
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn


class TestToolCallJson:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ('{"a": 1,}', {"a": 1}),
            ('{"a": [1, 2,],}', {"a": [1, 2]}),
            ('```json\n{"a": 1}\n```', {"a": 1}),
            ('{"content": "line one\nline two\tend"}', {"content": "line one\nline two\tend"}),
            ('{"a": "a comma, } in a string"}', {"a": "a comma, } in a string"}),
        ],
    )
    def test_common_local_model_mistakes_are_repaired(self, raw: str, expected: dict) -> None:  # type: ignore[type-arg]
        assert _loads_lenient(raw) == expected

    def test_a_cut_off_payload_still_raises_the_original_error(self) -> None:
        """The cut-off detection keys on "Unterminated"; repair must not mask it."""
        with pytest.raises(json.JSONDecodeError, match="Unterminated"):
            _loads_lenient('{"content": "half a fi')

    def test_valid_json_is_untouched(self) -> None:
        raw = '{"a": "x\\ny"}'
        assert _repair_json(raw) == raw


class TestCallsLeftInTheText:
    def test_hermes_qwen_format(self) -> None:
        text, calls = _calls_in_text(
            'Reading it.\n<tool_call>\n{"name": "read_file", "arguments": {"path": "a.py"}}\n</tool_call>'
        )
        assert text == "Reading it."
        assert [(c.name, c.arguments) for c in calls] == [("read_file", {"path": "a.py"})]

    def test_mistral_format_with_string_arguments(self) -> None:
        _, calls = _calls_in_text('[TOOL_CALLS][{"name": "list_dir", "arguments": "{\\"path\\": \\".\\"}"}]')
        assert [(c.name, c.arguments) for c in calls] == [("list_dir", {"path": "."})]

    @pytest.mark.parametrize(
        "text",
        [
            "Use <tool_call> tags to call tools.",
            '<tool_call>{"arguments": {}}</tool_call>',
            "plain answer",
        ],
    )
    def test_prose_is_left_alone(self, text: str) -> None:
        assert _calls_in_text(text) == (text, [])

    def test_ids_are_unique(self) -> None:
        body = '<tool_call>{"name": "a", "arguments": {}}</tool_call>'
        ids = {c.id for _ in range(5) for c in _calls_in_text(body)[1]}
        assert len(ids) == 5


def call(name: str, **arguments: object) -> ToolCall:
    return ToolCall(id=name, name=name, arguments=dict(arguments))


class TestWaves:
    @staticmethod
    def waves(calls: list[ToolCall]) -> list[list[str]]:
        mutating = {"write_file"}
        registry = SimpleNamespace(get=lambda n: SimpleNamespace(mutates=n in mutating))
        fake = SimpleNamespace(registry=registry)
        return [[c.name + ("+w" if c.arguments.get("write") else "") for c in wave] for wave in AgentLoop._waves(fake, calls)]  # type: ignore[arg-type]

    def test_a_writing_delegate_never_shares_a_wave_with_reads(self) -> None:
        got = self.waves([call("read_file"), call("delegate", write=True), call("grep")])
        assert got == [["read_file"], ["delegate+w"], ["grep"]]

    def test_writers_still_run_together(self) -> None:
        got = self.waves([call("delegate", write=True), call("delegate", write=True)])
        assert got == [["delegate+w", "delegate+w"]]

    def test_a_reading_delegate_is_a_read(self) -> None:
        assert self.waves([call("read_file"), call("delegate"), call("grep")]) == [["read_file", "delegate", "grep"]]


async def test_a_harness_error_around_a_tool_settles_its_row(harness, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    """An exception outside the tool's own `run` (permission check, hook) left the
    inbox row `executing`, reported later as a crash that never happened."""
    store, build, _ = harness
    provider = ScriptedProvider(tool_turn(("c1", "read_file", {"path": "x"})), text_turn("done"))
    loop = build(provider)

    async def explode(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("hook wiring broke")

    monkeypatch.setattr(loop.registry, "execute", explode)
    events = await run_turn(store, loop, "go")

    from ramp.session import events as ev

    assert any(isinstance(e, ev.TurnComplete) for e in events), "the turn carries on"
    assert await store.pending_entries("s1") == []
    results = [m.content or "" for m in await store.get_messages("s1") if m.role.value == "tool"]
    assert any("failed inside Waive" in r for r in results)
