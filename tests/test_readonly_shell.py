"""The shell, while planning.

Plan mode withholds every mutating tool, and `terminal` is mutating -- so the planning
agent could not run `git log` to learn a project's conventions or `git diff` to see what
was already in flight. Those are read-only questions and the plan is worse without them.

Every other harness surveyed takes the opposite trade: Claude Code, grok build and
opencode all leave the shell open while planning and rely on the prompt. opencode's
older prompt is the only one that names the vectors -- "Do NOT use sed, tee, echo, cat,
or ANY other bash command to manipulate files" -- which concedes that nothing structural
is stopping it.

So the predicate below is the load-bearing part, and it fails closed: a command is
allowed only if every chained segment starts with a listed program and carries no
redirection or substitution. A false refusal costs one message; a false allow costs a
write during the one mode whose entire promise is that nothing gets written.
"""

from __future__ import annotations

import pytest

from ramp.tool.readonly_shell import (
    READ_ONLY_GIT,
    READ_ONLY_PROGRAMS,
    check_read_only,
    is_read_only,
    refusal,
)


class TestWhatPlanningNeeds:
    @pytest.mark.parametrize(
        "command",
        [
            "git log --oneline -20",
            "git diff HEAD~3",
            "git status",
            "git show HEAD:src/main.py",
            "git blame src/core.py",
            "git branch",
            "git tag",
            "git config user.name",
            "git stash list",
            "git stash show -p",
            "git -C /repo stash list",
            "git reflog",
            "git reflog show",
            "gh pr view 42",
            "gh pr list -L 10",
            "gh pr diff 42",
            "gh pr checks 42",
            "gh issue list",
            "gh run view 123 --log",
            "gh repo view",
            "gh auth status",
            "gh search code 'exit_plan'",
            "rg 'def handle' src/",
            "grep -rn TODO .",
            "find . -name '*.py' -newer setup.py",
            "ls -la src/",
            "wc -l src/*.py",
            "cat pyproject.toml",
            "head -50 Makefile",
            "python3 --version",
            "jq '.scripts' package.json",
        ],
    )
    def test_it_allows_reading(self, command: str) -> None:
        assert is_read_only(command), f"planning needs {command!r}"

    def test_chained_reads_are_fine(self) -> None:
        assert is_read_only("cat pyproject.toml | head -20")
        assert is_read_only("ls -la && wc -l *.py")
        assert is_read_only("git log --oneline | grep fix | head -5")

    def test_leading_assignments_are_allowed(self) -> None:
        assert is_read_only("GIT_PAGER=cat git log -3")


class TestWhatItRefuses:
    @pytest.mark.parametrize(
        "command",
        [
            "git commit -m 'x'",
            "git push origin main",
            "git checkout -b feature",
            "git tag v1.0",
            "git config --global user.name Bob",
            # Bare stash IS `stash push`: it takes the working tree's changes away.
            "git stash",
            "git stash pop",
            "git config --unset user.name",
            "git config -e",
            # reflog is read-only until it isn't: expire destroys undo history.
            "git reflog expire --expire=now --all",
            "git reflog delete 'HEAD@{0}'",
            "gh pr merge 42",
            "gh pr create",
            "gh api repos/o/r/issues -f title=x",
            "gh auth login",
            "gh repo clone o/r",
            "gh release create v1",
            "rm -rf build/",
            "mv a.py b.py",
            "sed -i 's/a/b/' file.py",
            "make test",
            "uv run pytest",
            "npm install",
            "chmod +x script.sh",
        ],
    )
    def test_it_refuses_writing(self, command: str) -> None:
        assert not is_read_only(command)

    @pytest.mark.parametrize(
        "command",
        [
            "echo hi > file.txt",
            "cat a >> b",
            "ls &> out.log",
            "cat < input.txt > output.txt",
        ],
    )
    def test_redirection_writes_without_a_writing_program(self, command: str) -> None:
        """Every program here is on the list. The `>` is what does the damage."""
        assert not is_read_only(command)

    @pytest.mark.parametrize(
        "command",
        [
            "ls $(rm -rf /tmp/x)",
            "echo `git push`",
            "diff <(rm a) b",
        ],
    )
    def test_substitution_runs_something_unseen(self, command: str) -> None:
        assert not is_read_only(command)

    def test_one_bad_link_condemns_the_chain(self) -> None:
        """`ls` is fine. `ls; rm x` is not."""
        assert not is_read_only("ls; rm x")
        assert not is_read_only("git log && git push")
        assert not is_read_only("cat f || rm f")

    @pytest.mark.parametrize(
        "command",
        ["python3 -c 'open(\"x\",\"w\")'", "node script.js", "python -m build"],
    )
    def test_an_interpreter_can_write_anything(self, command: str) -> None:
        """`python3` is on the list only for `--version`. Given a script it is a
        general-purpose writer wearing a read-only name."""
        assert not is_read_only(command)

    def test_a_bare_assignment_changes_the_shell(self) -> None:
        assert not is_read_only("FOO=bar")

    def test_an_unparseable_command_is_refused(self) -> None:
        """Unparseable is not the same as safe."""
        assert not is_read_only("echo 'unbalanced")

    def test_an_unknown_program_is_refused(self) -> None:
        """Fails closed: the list is what is allowed, not what is banned."""
        assert not is_read_only("some-tool-nobody-heard-of --dry-run")

    def test_a_path_does_not_launder_a_program(self) -> None:
        assert not is_read_only("/usr/bin/rm x")
        assert is_read_only("/usr/bin/git log")


class TestTheListItself:
    def test_git_subcommands_are_a_subset_of_git(self) -> None:
        assert "git" in READ_ONLY_PROGRAMS
        assert "commit" not in READ_ONLY_GIT
        assert "push" not in READ_ONLY_GIT
        assert "log" in READ_ONLY_GIT

    def test_nothing_obviously_destructive_is_on_it(self) -> None:
        for banned in ("rm", "mv", "cp", "dd", "mkdir", "touch", "chmod", "chown",
                       "curl", "wget", "make", "npm", "pip", "uv", "tee", "sed", "awk"):
            assert banned not in READ_ONLY_PROGRAMS, f"{banned} can write"

    def test_an_empty_command_is_harmless(self) -> None:
        assert is_read_only("")
        assert is_read_only("   ")


class TestTheCorpusFixtures:
    """The 45%-of-all-errors regression suite.

    Every MUST-ALLOW line below was refused in real sessions (Aug 22-29) by the old
    substring/regex classifier — 79 refusals across 13 sessions, one of which spent
    26 attempts trying to learn a Node version. Each is verbatim from the DB.
    """

    @pytest.mark.parametrize("command", [
        "ls /usr/local/bin 2>/dev/null",
        'grep -n "setRainEnabled\\|reducedQuality\\|dispose" src/main.ts',
        'rg "foo|bar" src/',
        "cd /repo && git diff",
        "git -C /home/user/development/meridian diff",
        "node -v",
        "git log --oneline 2>&1 | head",
        "git -c core.pager=cat log -3",
        "git --git-dir=/r/.git log",
        "find . -name '*.py' > /dev/null",
        "cd /home/user/development/meridian && git status --short",
        "ls -la /usr/bin | grep -iE 'node|npm'",
        "sha256sum file.bin",
        "dpkg-query -l",
        "cat f.txt < /dev/null",
    ])
    def test_wrongly_denied_commands_now_allow(self, command: str) -> None:
        assert is_read_only(command), check_read_only(command)

    @pytest.mark.parametrize("command", [
        "cd /repo && rm -rf x",
        "git -C /path push",
        "cat <<EOF",
        "ls & rm x",
        "grep x f > results.txt",
        "echo hi >> log.txt",
        'echo "$(rm x)"',
        "dpkg -i package.deb",
        "git -C /repo config --global user.name x",
    ])
    def test_writes_still_deny(self, command: str) -> None:
        assert not is_read_only(command)

    def test_the_refusal_names_the_actual_reason(self) -> None:
        """The old text claimed git/grep/ls were available while denying all three —
        which taught the model to try 25 evasions instead of one correction."""
        text = refusal("git log && git push")
        assert "push" in text
        assert "are available" not in text

    def test_empty_command_does_not_crash_the_refusal(self) -> None:
        """The latent IndexError: splitlines()[0] on whitespace."""
        assert "refused" in refusal("   ")
