"""A child process sees an allowlist, never ramp's whole environment.

Before this, every spawn inherited ``os.environ``. On the box this was built on that
put a keyring password and a messaging token into every shell command the model ran
and every MCP server it started, while the transcript looked clean because the replay
filtered secret *names* out of what the model was shown.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.terminal import TerminalSession
from ramp.terminal.foreground import run_command
from ramp.tool.hooks import Hook, HookEvent, HookRunner
from ramp.util.env import BASE_NAMES, TERMINAL_EXTRA, child_env, is_secret

BASE = {
    "PATH": "/usr/bin",
    "HOME": "/home/u",
    "LC_ALL": "C.UTF-8",
    "XDG_RUNTIME_DIR": "/run/user/1000",
    "NVM_DIR": "/home/u/.nvm",
    "SSH_AUTH_SOCK": "/tmp/agent.sock",
    "XAUTHORITY": "/home/u/.Xauthority",
    "FOO": "bar",
    "AWS_REGION": "us-east-1",
    "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI",
    "GOG_KEYRING_PASSWORD": "hunter2",
    "OPENAI_API_KEY": "sk-not-really",
}


class TestTheAllowlist:
    def test_the_base_passes_and_nothing_else(self) -> None:
        env = child_env(base=BASE)
        assert env["PATH"] == "/usr/bin" and env["HOME"] == "/home/u"
        for name in ("FOO", "AWS_SECRET_ACCESS_KEY", "GOG_KEYRING_PASSWORD", "OPENAI_API_KEY"):
            assert name not in env

    def test_prefix_families_pass(self) -> None:
        env = child_env(base=BASE)
        assert {"LC_ALL", "XDG_RUNTIME_DIR", "NVM_DIR"} <= set(env)

    def test_a_glob_never_passes_a_secret(self) -> None:
        env = child_env(["AWS_*"], base=BASE)
        assert env["AWS_REGION"] == "us-east-1"
        assert "AWS_SECRET_ACCESS_KEY" not in env

    def test_an_exact_name_is_consent(self) -> None:
        assert child_env(["OPENAI_API_KEY"], base=BASE)["OPENAI_API_KEY"] == "sk-not-really"

    def test_a_negation_removes_a_base_name(self) -> None:
        assert "SSH_AUTH_SOCK" not in child_env(["!SSH_AUTH_SOCK"], base=BASE)

    def test_all_is_the_old_behaviour(self) -> None:
        assert child_env("all", base=BASE, extra={"X": "1"}) == {**BASE, "X": "1"}

    def test_extra_wins(self) -> None:
        env = child_env(base={**BASE, "PAGER": "less"}, extra=TERMINAL_EXTRA)
        assert env["PAGER"] == "cat" and env["GIT_TERMINAL_PROMPT"] == "0"

    def test_base_names_are_not_subject_to_the_secret_pattern(self) -> None:
        """They contain AUTH and are exactly what a toolchain needs."""
        assert is_secret("SSH_AUTH_SOCK") and is_secret("XAUTHORITY")
        env = child_env(base=BASE)
        assert "SSH_AUTH_SOCK" in env and "XAUTHORITY" in env

    def test_the_base_list_holds_no_secret_shaped_name_by_accident(self) -> None:
        surprising = {n for n in BASE_NAMES if is_secret(n)} - {"SSH_AUTH_SOCK", "XAUTHORITY"}
        assert not surprising, surprising


class TestThroughARealShell:
    async def test_the_agent_shell_does_not_see_a_parent_secret(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LEAKY_TOKEN", "should-not-arrive")
        result = await run_command("echo ${LEAKY_TOKEN:-unset}", workspace)
        assert result.stdout.strip() == "unset"

    async def test_path_and_home_reach_the_child(self, workspace: Path) -> None:
        result = await run_command('test -n "$PATH" && test -n "$HOME" && echo ok', workspace)
        assert result.stdout.strip() == "ok"

    async def test_a_user_export_reaches_the_next_command(self, workspace: Path, tmp_path: Path) -> None:
        session = TerminalSession.create(tmp_path / "logs")
        state = session.state_for_next_command()
        await run_command("export FOO=fromshell", workspace, state=state, env=session.child_env())
        result = await run_command("echo $FOO", workspace, state=state, env=session.child_env())
        assert result.stdout.strip() == "fromshell"

    async def test_passthrough_all_restores_inheritance(
        self, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LEAKY_TOKEN", "arrives-on-request")
        session = TerminalSession.create(tmp_path / "logs", env_passthrough="all")
        result = await run_command("echo $LEAKY_TOKEN", workspace, env=session.child_env())
        assert result.stdout.strip() == "arrives-on-request"

    async def test_git_in_the_agent_shell_never_prompts(self, workspace: Path) -> None:
        result = await run_command("echo $GIT_TERMINAL_PROMPT", workspace)
        assert result.stdout.strip() == "0"


class TestHooksAndDelivery:
    async def test_a_hook_runs_with_the_child_environment(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LEAKY_TOKEN", "should-not-arrive")
        hook = Hook(event=HookEvent.POST_TOOL, command="echo ${LEAKY_TOKEN:-unset}")
        hidden = await HookRunner([hook], workspace).run(HookEvent.POST_TOOL, "patch", {})
        assert hidden.output.strip().endswith("unset")

        shown = await HookRunner([hook], workspace, env_passthrough=["LEAKY_TOKEN"]).run(
            HookEvent.POST_TOOL, "patch", {}
        )
        assert shown.output.strip().endswith("should-not-arrive")

