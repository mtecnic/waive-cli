"""Session distillation: facts into memory with provenance, skill edits into proposals.

The core takes a scripted completer; the runtime path takes a scripted provider whose
non-streaming body is the mechanical model's reply. Nothing is applied until the whole
reply has validated, and a dry run writes nothing at all.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from ramp.agent.distill import (
    MAX_FACTS_PER_SESSION,
    DistillInputs,
    Fact,
    SkillProposal,
    distill,
    format_fact,
    parse_distillation,
    select_facts,
    select_proposals,
    skills_used,
)
from ramp.context.memory import PROVENANCE
from ramp.context.proposals import ProposalStore
from ramp.context.skills import SkillManager, write_skill_file
from ramp.provider.cache import DiscoveryResult
from ramp.provider.request import ModelInfo
from ramp.session.message import Message, Role, ToolCallRecord


def reply(facts: Sequence[dict[str, str]] = (), skills: Sequence[dict[str, str]] = ()) -> str:
    return "Here you go.\n```json\n" + json.dumps({"facts": list(facts), "skills": list(skills)}) + "\n```\n"


def scripted(*answers: str):  # type: ignore[no-untyped-def]
    calls: list[list[dict[str, str]]] = []
    queue = list(answers)

    async def complete(messages: list[dict[str, str]]) -> str:
        calls.append(messages)
        return queue.pop(0) if queue else "NOTHING"

    complete.calls = calls  # type: ignore[attr-defined]
    return complete


def conversation(n: int = 6) -> list[Message]:
    out: list[Message] = []
    for i in range(n):
        out.append(Message(role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"turn {i}", id=i + 1))
    return out


def inputs(**overrides: Any) -> DistillInputs:
    base = dict(session_id="abcdef1234567890", messages=conversation(), memory={}, owned_skills=["release"], other_skills=["tdd"], room=4000)
    base.update(overrides)
    return DistillInputs(**base)


class TestParsing:
    def test_a_fenced_block_parses_and_nothing_is_empty(self) -> None:
        facts, skills = parse_distillation(reply([{"scope": "project", "text": "Tests run  through uv"}]))  # type: ignore[misc]
        assert facts == [Fact("project", "Tests run through uv")] and skills == []
        assert parse_distillation("NOTHING") == ([], [])
        assert parse_distillation("  nothing \n") == ([], [])

    def test_bare_json_without_a_fence_is_accepted(self) -> None:
        assert parse_distillation('{"facts": [], "skills": []}') == ([], [])

    def test_malformed_and_wrong_shape_are_reasons(self) -> None:
        assert str(parse_distillation("```json\n{not json\n```")).startswith("not JSON")
        wrong = parse_distillation(reply([{"scope": "global", "text": "x"}]))
        assert isinstance(wrong, str) and "facts.0.scope" in wrong
        extra = parse_distillation('{"facts": [], "skills": [], "notes": 1}')
        assert isinstance(extra, str) and "notes" in extra


class TestSelection:
    def test_duplicates_in_any_form_are_skipped(self) -> None:
        existing = {"project": ["Tests run through uv (from session 12345678, 2026-09-01)"], "user": ["Prefers terse answers."]}
        facts = [
            Fact("project", "Tests run through uv"),
            Fact("project", "TESTS RUN THROUGH UV!"),
            Fact("user", "prefers terse answers"),
            Fact("project", "Deploys go through the staging box first"),
            Fact("project", "Deploys go through the staging box first"),
        ]
        kept, skipped = select_facts(facts, existing, room=4000, session_id="abcdef12")
        assert [f.text for f in kept] == ["Deploys go through the staging box first"]
        assert [why for _, why in skipped] == ["duplicate", "duplicate", "duplicate", "duplicate"]

    def test_caps_per_session_and_budget(self) -> None:
        facts = [Fact("project", f"Fact number {i} about the project") for i in range(8)]
        kept, skipped = select_facts(facts, {}, room=4000, session_id="abcdef12")
        assert len(kept) == MAX_FACTS_PER_SESSION
        assert [why for _, why in skipped] == ["over the per-session cap"] * 3
        kept, skipped = select_facts(facts[:3], {}, room=90, session_id="abcdef12")
        assert len(kept) == 1 and [why for _, why in skipped] == ["memory at budget"] * 2
        long = [Fact("project", "x" * 300)]
        assert select_facts(long, {}, room=4000, session_id="abcdef12")[1][0][1] == "too long"

    def test_proposals_only_patch_owned_and_never_shadow(self) -> None:
        proposals = [
            SkillProposal("patch", "release", "d", "body", "reason"),
            SkillProposal("patch", "tdd", "d", "body", "packaged"),
            SkillProposal("create", "tdd", "d", "body", "shadow"),
            SkillProposal("create", "Bad Name", "d", "body", ""),
            SkillProposal("create", "new-thing", "", "body", "no description"),
            SkillProposal("create", "deploy-runbook", "When deploying", "steps", ""),
            SkillProposal("create", "another", "d", "b", "over cap"),
        ]
        kept, skipped = select_proposals(proposals, ["release"], ["tdd"])
        assert [p.name for p in kept] == ["release", "deploy-runbook"]
        assert [why for _, why in skipped] == [
            "not a skill this profile owns",
            "a skill of that name exists",
            "bad name",
            "description missing or too long",
            "over the per-session cap",
        ]

    def test_provenance_format_and_regex_agree(self) -> None:
        line = format_fact(Fact("project", "Use uv"), "abcdef1234567890")
        assert PROVENANCE.search(line) and PROVENANCE.sub("", line) == "Use uv"

    def test_skills_used_come_from_skill_calls(self) -> None:
        messages = [
            Message(role=Role.ASSISTANT, content="", tool_calls=[
                ToolCallRecord(id="1", name="skill", arguments='{"action": "view", "name": "release"}'),
                ToolCallRecord(id="2", name="read_file", arguments='{"path": "x"}'),
                ToolCallRecord(id="3", name="skill", arguments="not json"),
                ToolCallRecord(id="4", name="skill", arguments='{"name": "release"}'),
            ])
        ]
        assert skills_used(messages) == ["release"]


class TestDistill:
    async def test_a_short_session_costs_nothing(self) -> None:
        complete = scripted()
        outcome = await distill(complete, inputs(messages=conversation(2)))
        assert not outcome.performed and complete.calls == []

    async def test_the_payload_names_memory_skills_and_the_visible_transcript(self) -> None:
        complete = scripted("NOTHING")
        hidden = Message(role=Role.USER, content="OLD HIDDEN TEXT", hidden=True, id=99)
        await distill(complete, inputs(messages=[hidden, *conversation()], memory={"project": ["Use uv (from session 11111111, 2026-09-01)"]}, skills_used=["release"]))
        payload = complete.calls[0][1]["content"]
        assert "[project] Use uv" in payload and "from session" not in payload.split("TRANSCRIPT")[0]
        assert "PATCHABLE SKILLS: release" in payload and "SKILLS USED THIS SESSION: release" in payload
        assert "OLD HIDDEN TEXT" not in payload and "turn 5" in payload

    async def test_nothing_is_reported_as_such(self) -> None:
        outcome = await distill(scripted("NOTHING"), inputs())
        assert not outcome.performed and outcome.reason == "nothing to save"

    async def test_a_malformed_reply_is_retried_once_with_a_nudge_then_reported(self) -> None:
        complete = scripted("garbage", "still garbage")
        outcome = await distill(complete, inputs())
        assert not outcome.performed and outcome.reason.startswith("malformed")
        assert len(complete.calls) == 2
        assert complete.calls[1][1]["content"].endswith("Reply with exactly that, or the single word NOTHING.")
        recovered = await distill(scripted("garbage", reply([{"scope": "user", "text": "Likes brevity"}])), inputs())
        assert recovered.performed and recovered.facts == [Fact("user", "Likes brevity")]

    async def test_facts_and_proposals_are_filtered_not_applied(self) -> None:
        answer = reply(
            [{"scope": "project", "text": "Deploys need the staging box"}, {"scope": "global", "text": "x"}][:1],
            [{"action": "patch", "name": "release", "description": "Cut a release", "body": "1. tag", "reason": "corrected"}],
        )
        outcome = await distill(scripted(answer), inputs())
        assert outcome.performed
        assert [f.text for f in outcome.facts] == ["Deploys need the staging box"]
        assert [p.name for p in outcome.proposals] == ["release"]


class TestProposals:
    def test_stage_list_diff_apply_discard(self, tmp_path: Path) -> None:
        skills_dir = tmp_path / "skills"
        write_skill_file(skills_dir, "release", "Cut a release", "1. tag\n2. push")
        store = ProposalStore(skills_dir)
        store.stage(name="release", description="Cut a release safely", body="1. changelog\n2. tag\n3. push", action="patch", reason="the tag came before the changelog", session_id="abcdef1234567890")
        store.stage(name="release", description="Cut a release safely", body="1. changelog\n2. tag\n3. push", action="patch", reason="second thoughts", session_id="abcdef1234567890")
        [pending] = store.list()
        assert pending.reason == "second thoughts" and pending.session_id.startswith("abcdef12")
        # Invisible to the loader.
        assert [s.name for s in SkillManager([skills_dir]).load()] == ["release"]
        manager = SkillManager([skills_dir])
        diff = store.diff("release", manager.get("release"))
        assert "-2. push" in diff and "+1. changelog" in diff and "release (proposed)" in diff
        written = store.apply("release")
        assert written == skills_dir / "release.md" and store.list() == []
        assert "changelog" in manager.get("release").content  # type: ignore[union-attr]
        store.stage(name="other", description="d", body="b", action="create", reason="", session_id="s")
        assert store.discard("other") and not store.discard("other")

    def test_a_directory_skill_is_patched_in_place(self, tmp_path: Path) -> None:
        """`waive skills add` installs `<name>/SKILL.md` beside the scripts it ships.
        Applying a proposal wrote the flat `<name>.md` regardless, so the directory
        kept the old text, the loader saw one name twice, and the reviewed patch was
        not the file the model would read."""
        skills_dir = tmp_path / "skills"
        installed = skills_dir / "deploy"
        (installed / "scripts").mkdir(parents=True)
        (installed / "scripts" / "ship.sh").write_text("#!/bin/sh\necho ship\n")
        (installed / "SKILL.md").write_text(
            "---\nname: deploy\ndescription: Ship it\n---\n\n1. build\n", encoding="utf-8"
        )
        store = ProposalStore(skills_dir)
        store.stage(
            name="deploy", description="Ship it safely", body="1. test\n2. build",
            action="patch", reason="the build went out untested", session_id="abcdef1234567890",
        )

        written = store.apply("deploy")

        assert written == installed / "SKILL.md"
        assert not (skills_dir / "deploy.md").exists(), "a second, flat copy of the skill"
        assert "1. test" in (installed / "SKILL.md").read_text(encoding="utf-8")
        assert (installed / "scripts" / "ship.sh").exists(), "the bundled script survives"
        loaded = SkillManager([skills_dir]).load()
        assert [s.name for s in loaded] == ["deploy"]
        assert "1. test" in loaded[0].content


@pytest.fixture
async def runtime_with(tmp_path: Path, isolated_home: Path, workspace: Path):  # type: ignore[no-untyped-def]
    """A Runtime whose mechanical model is a scripted non-streaming endpoint."""
    from ramp.cli.runtime import Runtime

    async def build(answers: list[str], *, config_extra: str = ""):  # type: ignore[no-untyped-def]
        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\n" + config_extra
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        queue = list(answers)
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "test", "max_model_len": 100000}]})
            if request.method != "POST" or json.loads(request.content).get("max_tokens") == 1:
                # The session's startup probes and prefix warm-up, not the distiller.
                return httpx.Response(404)
            seen.append(json.loads(request.content))
            text = queue.pop(0) if queue else "NOTHING"
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": {}})

        runtime.providers._endpoints["test"]._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        # Discovery has its own client; a session now checks its models when it opens.
        runtime.providers._discovery._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        runtime.providers._discovered["test"] = DiscoveryResult(
            address="http://test.lan", healthy=True, models=[ModelInfo(id="test", context_window=100000)]
        )
        return runtime, seen

    return build


async def _seed(runtime, session_id: str = "s1") -> None:  # type: ignore[no-untyped-def]
    session = await runtime.store.create_session(session_id=session_id)
    for message in conversation():
        message.id = None
        await runtime.store.add_message(session.id, message)


class TestRuntime:
    async def test_apply_writes_memory_with_provenance_and_stages_a_proposal(self, runtime_with) -> None:  # type: ignore[no-untyped-def]
        answer = reply(
            [{"scope": "project", "text": "Deploys need the staging box"}],
            [{"action": "create", "name": "deploy-runbook", "description": "When deploying", "body": "1. staging\n2. prod", "reason": "worked out here"}],
        )
        runtime, seen = await runtime_with([answer, answer])
        try:
            await _seed(runtime)
            dry = await runtime.distill_session("s1", apply=False)
            assert dry.performed and [f.text for f in dry.facts] == ["Deploys need the staging box"]
            assert runtime.memory.read("project") == "" and await runtime.store.digest_for("s1") is None
            assert not (runtime.paths.skills_dir / ".proposals").exists()

            applied = await runtime.distill_session("s1", apply=True)
            assert applied.performed
            line = runtime.memory.lines("project")[0]
            assert line.startswith("Deploys need the staging box (from session s1")
            [proposal] = ProposalStore(runtime.paths.skills_dir).list()
            assert proposal.name == "deploy-runbook" and proposal.action == "create"
            assert not (runtime.paths.skills_dir / "deploy-runbook.md").exists()
            digest = await runtime.store.digest_for("s1")
            assert digest is not None and digest.facts_added == 1 and digest.proposals == 1 and digest.error is None
            assert seen[0]["messages"][0]["role"] == "system"
            assert seen[0].get("chat_template_kwargs") == {"enable_thinking": False}

            again = await runtime.distill_session("s1", apply=True)
            assert not again.performed and again.reason == "already distilled"
            assert len(seen) == 2  # the apply pass and its dry run, nothing more
        finally:
            await runtime.aclose()

    async def test_a_malformed_reply_records_an_error_and_writes_nothing(self, runtime_with) -> None:  # type: ignore[no-untyped-def]
        runtime, _seen = await runtime_with(["nope", "still nope"])
        try:
            await _seed(runtime)
            outcome = await runtime.distill_session("s1", apply=True)
            assert not outcome.performed and outcome.reason.startswith("malformed")
            assert runtime.memory.read("project") == ""
            digest = await runtime.store.digest_for("s1")
            assert digest is not None and digest.error is not None and digest.facts_added == 0
        finally:
            await runtime.aclose()

    async def test_auto_apply_writes_the_skill_instead_of_staging(self, runtime_with) -> None:  # type: ignore[no-untyped-def]
        answer = reply([], [{"action": "create", "name": "deploy-runbook", "description": "When deploying", "body": "1. go", "reason": "r"}])
        runtime, _ = await runtime_with([answer], config_extra="skills:\n  auto_apply_proposals: true\n")
        try:
            await _seed(runtime)
            await runtime.distill_session("s1", apply=True)
            assert (runtime.paths.skills_dir / "deploy-runbook.md").is_file()
            assert ProposalStore(runtime.paths.skills_dir).list() == []
        finally:
            await runtime.aclose()

    async def test_distill_on_end_fires_from_aclose_and_is_bounded(self, runtime_with, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
        from ramp.cli import runtime as runtime_module

        answer = reply([{"scope": "user", "text": "Likes terse answers"}])
        runtime, _ = await runtime_with([answer], config_extra="memory:\n  distill_on_end: true\n")
        session, actor, _loop = await runtime.start_session()
        for message in conversation():
            message.id = None
            await runtime.store.add_message(session.id, message)
        await actor.stop()
        await runtime.aclose()
        assert runtime.memory.lines("user")[0].startswith("Likes terse answers (from session")

        # Bounded: a completer that never returns cannot hold shutdown.
        runtime, _ = await runtime_with([], config_extra="memory:\n  distill_on_end: true\n")
        session, actor, _loop = await runtime.start_session()
        for message in conversation():
            message.id = None
            await runtime.store.add_message(session.id, message)
        await actor.stop()

        import asyncio

        async def never(_messages: list[dict[str, str]]) -> str:
            await asyncio.Event().wait()
            return ""

        before = runtime.memory.lines("user")
        monkeypatch.setattr(runtime_module, "DISTILL_SHUTDOWN_TIMEOUT", 0.05)
        monkeypatch.setattr(runtime, "distiller", lambda: never)
        await asyncio.wait_for(runtime.aclose(), timeout=5.0)
        assert runtime.memory.lines("user") == before


class TestCli:
    def test_proposals_review_and_discard(self, isolated_home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from typer.testing import CliRunner

        from ramp.cli.main import app

        (isolated_home / "config.yaml").write_text("providers:\n  - name: test\n    url: http://test.lan\n")
        monkeypatch.chdir(workspace)
        skills_dir = isolated_home / "profiles" / "default" / "skills"
        write_skill_file(skills_dir, "release", "Cut a release", "1. tag")
        ProposalStore(skills_dir).stage(name="release", description="Cut a release safely", body="1. changelog\n2. tag", action="patch", reason="corrected", session_id="abcdef1234567890")
        ProposalStore(skills_dir).stage(name="orphan", description="d", body="b", action="create", reason="r", session_id="abcdef1234567890")

        listed = CliRunner().invoke(app, ["skills", "proposals"])
        assert listed.exit_code == 0 and "release" in listed.output and "corrected" in listed.output
        reviewed = CliRunner().invoke(app, ["skills", "review", "release", "--yes"])
        assert reviewed.exit_code == 0, reviewed.output
        assert "+1. changelog" in reviewed.output and "changelog" in (skills_dir / "release.md").read_text()
        assert CliRunner().invoke(app, ["skills", "discard", "orphan"]).exit_code == 0
        assert CliRunner().invoke(app, ["skills", "discard", "orphan"]).exit_code == 1
        assert ProposalStore(skills_dir).list() == []
