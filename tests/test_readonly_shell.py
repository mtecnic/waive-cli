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
    GATED_PROGRAMS,
    READ_ONLY_GIT,
    READ_ONLY_PROGRAMS,
    VERSION_ONLY_INTERPRETERS,
    check_read_only,
    explain,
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
        # `pip`, `uv` and `npm` left this list on 2026-09-11 and joined GATED_PROGRAMS:
        # they read under one verb and write under another, exactly like git, and
        # refusing the whole program refused `pip show` along with `pip install`.
        # The rest stay off: curl/wget write with -o and fetching is web_fetch's job,
        # sed writes with -i, awk and tee write through syntax this cannot see.
        for banned in ("rm", "mv", "cp", "dd", "mkdir", "touch", "chmod", "chown",
                       "curl", "wget", "make", "tee", "sed", "awk", "dpkg", "ldd"):
            assert banned not in READ_ONLY_PROGRAMS, f"{banned} can write"

    def test_every_gated_name_is_on_the_list_it_gates(self) -> None:
        assert set(GATED_PROGRAMS) <= READ_ONLY_PROGRAMS
        assert set(VERSION_ONLY_INTERPRETERS) <= READ_ONLY_PROGRAMS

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
        "git -C /home/user/projects/harbor diff",
        "node -v",
        "git log --oneline 2>&1 | head",
        "git -c core.pager=cat log -3",
        "git --git-dir=/r/.git log",
        "find . -name '*.py' > /dev/null",
        "cd /home/user/projects/harbor && git status --short",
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


GATED_WRITES = [
    "git push origin main",
    "gh pr merge 42",
    "hg commit -m x",
    "hg push",
    "svn commit -m x",
    "svn delete f",
    "pip install requests",
    "pip3 uninstall requests",
    "uv run pytest",
    "uv pip install x",
    "uv cache clean",
    "npm install",
    "npm run build",
    # Bare tmux and bare screen START a session -- the same trap as bare `git stash`,
    # where the form with no verb is the writing form.
    "tmux",
    "tmux kill-session -t 0",
    "tmux new-session -d",
    "screen",
    "screen -S work",
    # The whole point of the builtin is to run a program past every function and
    # alias, which is exactly what plan mode withholds.
    "command rm -rf build",
]

GATED_READS = [
    "git log --oneline -5",
    "gh pr view 42",
    "hg log",
    "hg status",
    "svn info",
    "svn log -l 5",
    "pip list",
    "pip show textual",
    "pip3 freeze",
    "uv --version",
    "uv pip list",
    "uv pip show textual",
    "uv tree",
    "uv python list",
    "uv tool list",
    "npm ls three",
    "npm view three version",
    "npm -v",
    "tmux -V",
    "tmux ls",
    "tmux list-sessions",
    "tmux list-panes -a",
    "screen -ls",
    "command -v uv",
]


class TestTheGatedPrograms:
    """`hg` and `svn` sat on the read-only list under a comment claiming they were
    "subcommand-gated below" while nothing gated them, so `hg commit`, `hg push` and
    `svn commit` all passed the gate during the one mode whose promise is that nothing
    changes. Found 2026-09-11 while rendering the list into the prompt -- the comment
    was the design and the code was the bug.

    Every name in GATED_PROGRAMS needs a line in BOTH tables below: being listed is
    being gated, and a name with no writing form pinned here is a name nobody checked.
    """

    WRITES = GATED_WRITES
    READS = GATED_READS

    @pytest.mark.parametrize("command", WRITES)
    def test_the_writing_forms_are_refused(self, command: str) -> None:
        assert not is_read_only(command), f"{command!r} is not a read"

    @pytest.mark.parametrize("command", READS)
    def test_the_reading_forms_run(self, command: str) -> None:
        assert is_read_only(command), check_read_only(command)

    def test_every_gated_program_appears_in_both_tables(self) -> None:
        """A gate nobody pinned is a gate nobody checked -- which is how hg and svn
        stayed open for a fortnight behind a comment saying they were shut."""
        for program in GATED_PROGRAMS:
            assert any(c.split()[0] == program for c in self.WRITES), f"{program}: no write pinned"
            assert any(c.split()[0] == program for c in self.READS), f"{program}: no read pinned"


class TestTheSeptemberCorpus:
    """The second regression suite, from session 61e23bf7 (2026-09-11).

    A planning session about a terminal-session TUI: nine turns, five refusals, no
    plan, and the user left after 3m14s. Every line below is verbatim from the store.
    Across 40 sessions that had ever entered plan mode, exactly one reached `exit_plan`.
    """

    @pytest.mark.parametrize("command", [
        "pip list 2>/dev/null | grep -iE 'textual|pexpect|pty|libtmux'; which uv; tmux -V",
        "ls ~/.local/bin | grep -iE '^uv$'; tmux -V; tmux ls 2>&1 | head -5; who | head",
        "command -v uv; ls /home/user/.cargo/bin 2>/dev/null; head -1 ~/.local/bin/ramp",
        "ls -la /home/user/development/muxter; which tmux screen; python3 --version; uv --version",
        "tmux list-sessions 2>/dev/null | head",
        # A plan about processes and terminals cannot be written without these.
        "who; w; tty",
        "ps aux | grep -c bash; pgrep -a tmux",
        "ss -ltnp 2>/dev/null | head",
        "od -c /usr/bin/tmux | head -2",
        "xxd -l 16 /usr/bin/tmux",
    ])
    def test_wrongly_denied_commands_now_allow(self, command: str) -> None:
        assert is_read_only(command), check_read_only(command)

    def test_the_interpreter_probe_is_still_refused_but_names_the_way_through(self) -> None:
        """`python3 -c "import x; print(x.__version__)"` is the most-repeated refusal in
        the store, because "is this package installed" had no allowed answer at all. The
        ban is right; the dead end was not."""
        text = refusal('python3 -c "import textual; print(textual.__version__)"')
        assert "can write anything" in text
        assert "pip show" in text

    @pytest.mark.parametrize("command,alternative", [
        ("curl https://example.test/x", "web_fetch"),
        ("wget https://example.test/x", "web_fetch"),
        ("sed -n 95,150p PLAN.md", "read_file"),
        ("node -e 'console.log(1)'", "npm ls"),
    ])
    def test_a_refusal_names_the_tool_that_does_the_job(
        self, command: str, alternative: str
    ) -> None:
        assert alternative in refusal(command)


class TestTheRefusalReportsEveryPart:
    """One bad link still condemns the chain -- but the model has to be told which link.

    The judge stopped at the first bad segment and the message quoted the first 80
    characters of the line, so a five-part probe came back as one word of explanation
    and the model retried by deletion: five turns, one segment removed each time.
    """

    COMPOUND = (
        "ls -la /home/user/development/muxter; cat README.md; which tmux; "
        'python3 --version; uv --version; uv run python -c "import textual"'
    )

    def test_it_names_every_refused_part_not_just_the_first(self) -> None:
        verdict = explain("ls; rm -rf x; cat f; git push")
        assert [r.raw for r in verdict.refused] == ["rm -rf x", "git push"]
        assert verdict.allowed == ("ls", "cat f")
        text = refusal("ls; rm -rf x; cat f; git push")
        assert "rm" in text and "push" in text

    def test_it_names_the_parts_that_were_fine(self) -> None:
        text = refusal(self.COMPOUND)
        assert "which tmux" in text
        assert "python3 --version" in text
        assert "uv --version" in text
        assert "Refused 1 of 6 parts" in text

    def test_the_count_lets_the_model_see_the_scale_of_its_mistake(self) -> None:
        assert "Refused 2 of 4 parts" in refusal("ls; rm x; cat f; git push")

    def test_a_single_part_keeps_the_original_shape(self) -> None:
        """Nothing passed, so there is nothing to report but the reason."""
        text = refusal("rm -rf build")
        assert "was refused" in text
        assert "parts" not in text

    def test_a_whole_line_refusal_is_not_attributed_to_a_segment(self) -> None:
        """A substitution or a heredoc means the parse cannot say what would run, so
        the segments are never judged and the message must not pretend otherwise."""
        verdict = explain("ls $(rm -rf /tmp/x)")
        assert verdict.blocker is not None
        assert verdict.allowed == () and verdict.refused == ()
        assert "substitution" in refusal("ls $(rm -rf /tmp/x)")

    def test_the_list_is_bounded(self) -> None:
        """A refusal listing forty segments would cost more than the output would."""
        text = refusal("; ".join(["ls"] * 40) + "; rm x")
        assert "more)" in text
        assert len(text) < 800

    def test_check_read_only_still_answers_with_the_first_reason(self) -> None:
        """`explain` is the wider face of the same judgement, not a second opinion."""
        assert check_read_only("ls; rm x; git push") == explain("ls; rm x; git push").reason
        assert check_read_only("ls -la") is None


class TestThePromptSaysWhatTheGateDoes:
    """The prompt said "run read-only commands as much as you need" and named nothing,
    so the model discovered the allowlist by trial. The list is a constant, so the
    prompt renders it from the gate itself -- there is no second copy to drift."""

    def test_the_plan_prompt_renders_the_real_list(self) -> None:
        from ramp.context.prompt import plan_mode_section

        text = plan_mode_section(("**/PLAN.md",))
        for program in ("rg", "grep", "ls", "who", "od"):
            assert program in text
        for program in GATED_PROGRAMS:
            assert program in text

    def test_it_warns_that_the_whole_line_is_judged_as_one(self) -> None:
        from ramp.context.prompt import plan_mode_section

        assert "whole line is judged as one" in plan_mode_section(("**/PLAN.md",))

    def test_nothing_that_writes_is_advertised(self) -> None:
        from ramp.context.prompt import plan_mode_section

        text = plan_mode_section(("**/PLAN.md",))
        listed = text.split("allow-listed while planning: ")[1].split(".")[0]
        for banned in ("rm", "curl", "sed", "tee", "make"):
            assert f" {banned}," not in listed and not listed.startswith(f"{banned},")
