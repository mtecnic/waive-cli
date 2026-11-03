"""Telling someone how to install what is missing — for the install they are running.

`ModuleNotFoundError: No module named 'playwright'` is true and useless. Which command
fixes it depends on how ramp was installed, and getting that wrong cost a real debugging
session: `waive` on the reporting machine is a `uv tool install --editable`, so code
changes took effect immediately and dependency changes did not. playwright ended up
installed in two interpreters that were not the one waive runs under.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ramp.util import install


class TestTheAdviceFitsTheInstall:
    def test_a_uv_tool_install_is_told_to_reinstall(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`uv pip install` into a tool environment is the wrong advice: the dependency
        set is fixed at install time."""
        monkeypatch.setattr(sys, "prefix", "/home/x/.local/share/uv/tools/ramp")

        advice = install.remedy("playwright")

        assert advice.startswith("uv tool install --force --editable")

    def test_a_virtualenv_is_told_to_pip_install(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "prefix", "/home/x/dev/ramp/.venv")
        monkeypatch.setattr(sys, "base_prefix", "/usr")

        assert install.remedy("playwright") == "uv pip install playwright"

    def test_a_bare_interpreter_is_told_to_install_for_the_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "prefix", "/usr")
        monkeypatch.setattr(sys, "base_prefix", "/usr")

        assert install.remedy("playwright") == "pip install --user playwright"

    def test_the_tool_case_explains_why_uv_sync_will_not_help(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sentence that would have saved the session."""
        monkeypatch.setattr(sys, "prefix", "/home/x/.local/share/uv/tools/ramp")

        message = install.missing("playwright", "the browser tool")

        assert "uv sync" in message
        assert "fixed at install time" in message


class TestDetection:
    def test_it_keys_on_the_prefix_not_the_interpreter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Resolving sys.executable follows a symlink out to the real interpreter --
        on the reporting machine, from `.../uv/tools/ramp/bin/python3` to
        `.../uv/python/cpython-3.11.15-.../bin/python3.11` -- which discards the very
        path being looked for. The first version of this did exactly that and reported
        every tool install as a plain virtualenv."""
        monkeypatch.setattr(sys, "prefix", "/home/x/.local/share/uv/tools/ramp")
        monkeypatch.setattr(
            sys, "executable", "/home/x/.local/share/uv/python/cpython-3.11/bin/python3"
        )

        assert install._tool_root() == Path("/home/x/.local/share/uv/tools/ramp")

    def test_an_ordinary_venv_is_not_a_tool_install(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "prefix", "/home/x/dev/ramp/.venv")

        assert install._tool_root() is None


class TestWhatTheUserSees:
    def test_the_message_names_the_package_and_the_purpose(self) -> None:
        message = install.missing("python-docx", "reading .docx files")

        assert "python-docx" in message
        assert "reading .docx files" in message

    def test_a_second_step_is_included_when_there_is_one(self) -> None:
        """playwright needs its browser downloading after the package installs, and
        saying so up front saves a round trip."""
        message = install.missing("playwright", "the browser tool", "playwright install chromium")

        assert "playwright install chromium" in message


class TestTheToolsThatUseIt:
    async def test_a_missing_playwright_is_actionable(self, tmp_path: Path) -> None:
        """The import used to sit outside the try, so this surfaced as a bare
        ModuleNotFoundError with no hint about which interpreter needed the package."""
        import builtins

        from ramp.browser.session import BrowserSession, BrowserUnavailable

        real = builtins.__import__

        def blocked(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("playwright"):
                raise ImportError("No module named 'playwright'")
            return real(name, *args, **kwargs)  # type: ignore[arg-type]

        builtins.__import__ = blocked
        try:
            session = BrowserSession(screenshot_dir=tmp_path)
            with pytest.raises(BrowserUnavailable, match="playwright"):
                await session.goto("https://example.invalid")
        finally:
            builtins.__import__ = real

    def test_a_missing_document_parser_is_actionable(self) -> None:
        from ramp.file.documents import MissingDependency

        message = str(MissingDependency("python-docx", "docx"))

        assert "python-docx" in message
        assert "install" in message


class TestProgramsThatAreNotPythonPackages:
    """ripgrep and git are not `pip install`-able, and the commonest missing tool of all
    is whatever a shell command reached for and did not find."""

    def test_it_uses_whichever_package_manager_is_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            install.shutil, "which", lambda name: "/usr/bin/dnf" if name == "dnf" else None
        )

        assert install.program_remedy("jq") == "sudo dnf install jq"

    def test_it_says_nothing_when_no_manager_is_known(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Better silence than an `apt install` on a box with no apt."""
        monkeypatch.setattr(install.shutil, "which", lambda name: None)

        assert install.program_remedy("jq") is None
        assert "not on PATH" in install.missing_program("jq", "the thing")

    def test_a_package_named_differently_from_its_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            install.shutil, "which", lambda name: "/usr/bin/apt-get" if name == "apt-get" else None
        )

        assert install.program_remedy("rg") == "sudo apt install ripgrep"
        assert install.program_remedy("fd") == "sudo apt install fd-find"

    def test_a_path_is_not_a_package(self) -> None:
        """An MCP server configured as `/opt/thing/server` is a path, not something a
        package manager has heard of."""
        assert install.program_remedy("/opt/thing/server") is None
        assert "not on PATH" in install.missing_program("/opt/thing/server", "the server")

    def test_the_same_command_differs_by_manager(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """fd is `fd-find` on apt and `fd` on brew. One table, keyed both ways."""
        monkeypatch.setattr(
            install.shutil, "which", lambda name: "/opt/brew" if name == "brew" else None
        )

        assert install.program_remedy("fd") == "brew install fd"


class TestAShellThatCouldNotFindTheProgram:
    @pytest.mark.parametrize(
        "stderr,expected",
        [
            ("bash: line 1: shellcheck: command not found", "shellcheck"),
            ("/bin/bash: line 2: jq: command not found", "jq"),
            ("sh: 1: fd: not found", "fd"),
            ("zsh: command not found: rg", "rg"),
        ],
    )
    def test_it_reads_the_program_out_of_the_message(
        self, stderr: str, expected: str
    ) -> None:
        assert install.not_found_in(stderr) == expected

    def test_prose_mentioning_the_words_is_not_a_missing_program(self) -> None:
        """A grep whose output happens to contain the phrase must not produce advice."""
        assert install.not_found_in("the docs say command not found: fake") is None
        assert install.not_found_in("checked 4 files, command not found anywhere") is None

    def test_exit_127_alone_is_not_enough(self) -> None:
        """A script is free to exit 127 for its own reasons."""
        assert install.shell_hint(127, "some other failure") is None

    def test_a_nonzero_exit_that_is_not_127_is_left_alone(self) -> None:
        assert install.shell_hint(1, "bash: line 1: jq: command not found") is None

    def test_the_hint_names_the_program_and_the_fix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            install.shutil, "which", lambda name: "/opt/brew" if name == "brew" else None
        )

        hint = install.shell_hint(127, "bash: line 1: shellcheck: command not found")

        assert hint is not None
        assert "shellcheck" in hint and "brew install shellcheck" in hint

    def test_python_points_at_python3_rather_than_a_package_manager(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Debian ships no bare `python`; the fix is retyping, not installing. A live
        session was told `brew install python` on a box with python3 on PATH."""
        monkeypatch.setattr(
            install.shutil,
            "which",
            lambda name: "/usr/bin/python3" if name == "python3" else "/opt/brew",
        )

        hint = install.shell_hint(127, "/bin/bash: line 2: python: command not found")

        assert hint is not None
        assert "use python3" in hint and "Install it with" not in hint

    def test_with_no_alias_present_python_still_gets_install_advice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            install.shutil, "which", lambda name: "/opt/brew" if name == "brew" else None
        )

        hint = install.shell_hint(127, "/bin/bash: line 2: python: command not found")

        assert hint == "python is not installed. Install it with: brew install python"


class TestItReachesTheModel:
    async def test_a_missing_command_is_explained_in_the_tool_output(
        self, tmp_path: Path
    ) -> None:
        """The whole point: the agent reads this and can install the thing itself."""
        from ramp.terminal.foreground import run_command

        result = await run_command("ramp-no-such-program-xyz --help", tmp_path)

        assert result.exit_code == 127
        rendered = result.render()
        assert "ramp-no-such-program-xyz is not installed" in rendered

    async def test_an_ordinary_failure_gains_no_install_advice(
        self, tmp_path: Path
    ) -> None:
        from ramp.terminal.foreground import run_command

        result = await run_command("exit 127", tmp_path)

        assert "not installed" not in result.render()

    async def test_a_missing_git_says_how_to_get_git(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A box without git got `git is not available: [Errno 2] No such file or
        directory: 'git'`, which is the exception, not an answer."""
        import asyncio

        from ramp.util import git

        async def no_git(*args: object, **kwargs: object) -> object:
            raise FileNotFoundError(2, "No such file or directory", "git")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", no_git)

        with pytest.raises(git.GitError, match="not on PATH"):
            await git.run_git(tmp_path, "status")
