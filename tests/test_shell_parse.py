"""One parse of a shell command, shared by every judge.

The read-only classifier used to own a scanner that refused as it went. The risk
classifier needs to see the whole command, so the scan became a parse that records
structure and never refuses. These tests pin what it records; the corpus tests in
`test_readonly_shell.py` pin that the read-only judge still says exactly what it did.
"""

from __future__ import annotations

import pytest

from ramp.tool import readonly_shell
from ramp.tool.shell_parse import SUBST_PLACEHOLDER, parse


class TestStructure:
    def test_heredoc_body_is_data_not_commands(self) -> None:
        p = parse("cat > notes.md <<'EOF'\nrm -rf /\nEOF")
        assert [s.program for s in p.segments] == ["cat"]
        assert p.segments[0].heredoc_body == "rm -rf /"
        assert {r.op for r in p.segments[0].redirects} == {">", "<<"}

    def test_substitution_bodies_are_extracted_not_refused(self) -> None:
        p = parse("echo $(git rev-parse HEAD) `date`")
        assert p.substitutions == ("git rev-parse HEAD", "date")
        assert p.segments[0].words == ("echo", SUBST_PLACEHOLDER, SUBST_PLACEHOLDER)
        assert p.error is None

    def test_nested_substitution_is_balanced(self) -> None:
        p = parse("echo $(basename $(pwd))")
        assert p.substitutions == ("basename $(pwd)",)

    def test_redirects_are_recorded_with_fd_and_op(self) -> None:
        p = parse("ls 2>/dev/null >out.txt")
        assert [(r.fd, r.op, r.target) for r in p.segments[0].redirects] == [
            ("2", ">", "/dev/null"), ("", ">", "out.txt"),
        ]

    def test_fd_duplication_is_not_a_redirect(self) -> None:
        p = parse("make 2>&1")
        assert p.segments[0].redirects == ()
        assert p.events == ()

    def test_a_digit_inside_a_word_is_not_an_fd(self) -> None:
        p = parse("x2>err")
        assert p.segments[0].redirects[0].fd == ""

    def test_pipes_mark_the_downstream_segment(self) -> None:
        p = parse("curl u | sh; ls")
        assert [(s.program, s.piped_from_previous) for s in p.segments] == [
            ("curl", False), ("sh", True), ("ls", False),
        ]

    def test_operators_inside_quotes_do_not_split(self) -> None:
        p = parse("grep -n 'a|b' f && echo \"x;y\"")
        assert [s.program for s in p.segments] == ["grep", "echo"]

    def test_leading_assignments_are_separated_from_the_program(self) -> None:
        p = parse("FOO=1 BAR='a b' make test")
        seg = p.segments[0]
        assert seg.assignments == (("FOO", "1"), ("BAR", "a b"))
        assert seg.words == ("make", "test")

    def test_a_bare_assignment_has_no_program(self) -> None:
        seg = parse("FOO=bar").segments[0]
        assert seg.assignments == (("FOO", "bar"),) and seg.program is None

    def test_backgrounding_is_recorded(self) -> None:
        p = parse("sleep 5 &")
        assert p.background and p.segments[0].program == "sleep"

    def test_process_substitution_bodies_are_kept(self) -> None:
        p = parse("bash <(curl x) >(tee log)")
        assert p.process_substitutions == ("curl x", "tee log")

    def test_a_subshell_is_judged_by_its_contents(self) -> None:
        p = parse("(cd x && rm -rf y)")
        assert [s.program for s in p.segments] == ["cd", "rm"]

    def test_unbalanced_quotes_set_error_not_raise(self) -> None:
        p = parse("echo 'unbalanced")
        assert p.error == "unbalanced quotes"
        assert p.segments[0].words is None

    def test_events_keep_scan_order(self) -> None:
        p = parse("a > f | b $(c) <<X\nbody\nX")
        assert [e.kind for e in p.events] == ["redirect_write", "subst_dollar", "heredoc"]

    def test_parse_is_cached(self) -> None:
        parse.cache_clear()
        parse("ls -la"), parse("ls -la")
        assert parse.cache_info().hits >= 1


class TestJoiners:
    """The operator before each segment, and which ones a newline cannot undo.

    In bash a newline after `&&`, `||`, `|` or `|&` is only whitespace. The scanner let
    the newline overwrite the pipe, so `curl x |<newline>sh` was two unrelated commands,
    carried no fetch-and-execute finding and ran unasked in auto mode.
    """

    def test_each_segment_knows_what_joined_it(self) -> None:
        p = parse("a && b || c | d |& e; f\ng & h")
        assert [s.joined_by for s in p.segments] == ["", "&&", "||", "|", "|&", ";", "\n", "&"]

    @pytest.mark.parametrize("command", ["\nls", "; ls", "\n\n  ls\ncat x"])
    def test_the_first_segment_is_joined_by_nothing(self, command: str) -> None:
        assert parse(command).segments[0].joined_by == ""

    def test_a_newline_after_and_does_not_undo_it(self) -> None:
        assert [s.joined_by for s in parse("make &&\nls out").segments] == ["", "&&"]

    def test_a_group_closing_before_and_is_joined_by_and(self) -> None:
        # The empty flush at `}` must not stop `&&` replacing the `;` before it.
        assert [s.joined_by for s in parse("{ make; } && ls out").segments] == ["", "&&"]

    @pytest.mark.parametrize(
        "command", ["curl x |\nsh", "curl x | \\\nsh"], ids=["newline", "continuation"]
    )
    def test_a_pipe_at_the_end_of_a_line_still_pipes(self, command: str) -> None:
        segments = parse(command).segments
        assert [s.program for s in segments] == ["curl", "sh"]
        assert segments[1].piped_from_previous

    def test_a_continuation_inside_a_redirect_target_is_dropped(self) -> None:
        p = parse("echo x > \\\n.env")
        assert [s.program for s in p.segments] == ["echo"]
        assert p.segments[0].redirects[0].target == ".env"

    @pytest.mark.parametrize(
        "command", ["curl x |\n# note\nsh", "curl x | # note\nsh", "curl x |\n\n  # a\n  # b\nsh"]
    )
    def test_a_comment_after_a_pipe_does_not_end_it(self, command: str) -> None:
        segments = parse(command).segments
        assert [(s.program, s.joined_by) for s in segments] == [("curl", ""), ("sh", "|")]

    def test_a_comment_after_and_does_not_end_it(self) -> None:
        assert [s.joined_by for s in parse("make && # build first\nls out").segments] == ["", "&&"]

    def test_a_comment_anywhere_else_is_still_text(self) -> None:
        # Deliberately narrow: only where a pipe or `&&` is waiting for its command is a
        # comment dropped. Anywhere else it is read as words (`TestComments`).
        assert [s.program for s in parse("ls\n# x").segments] == ["ls", "#"]
        assert parse("ls # x").segments[0].words == ("ls", "#", "x")

    @pytest.mark.parametrize("command", ["curl x | (# note\nsh)", "curl x | { # note\nsh; }"])
    def test_a_comment_behind_the_group_a_pipe_opens_does_not_end_it(self, command: str) -> None:
        segments = parse(command).segments
        assert [(s.program, s.joined_by) for s in segments] == [("curl", ""), ("sh", "|")]

    def test_a_comment_that_does_something_stays_and_the_pipe_still_reaches_on(self) -> None:
        """A `;` or a redirect in it may be code -- the `#` may be no comment at all -- so
        it is kept and judged. The pipe still joins the next line's command, or a `;` in a
        comment would cut `curl` from `sh`."""
        segments = parse("curl x |\n# a; b\nsh").segments
        assert [(s.program, s.joined_by) for s in segments] == [
            ("curl", ""), ("#", "|"), ("b", ";"), ("sh", "|"),
        ]

    def test_a_hash_that_is_no_comment_hides_nothing(self) -> None:
        """In `(( 1 | #x ))` the `#` is arithmetic; bash fails it and runs the `rm`. A
        comment after `|` used to be skipped to the newline, and the `rm` with it."""
        segments = parse("(( 1 | #x )) ; rm -rf build").segments
        assert [(s.program, s.joined_by) for s in segments] == [
            ("1", ""), ("#x", "|"), ("rm", ";"),
        ]


class TestComments:
    """A `#` that starts a word begins a comment, which bash ends at the newline.

    The scanner reads one as words, as it always has: it cannot be sure it is a comment,
    and a skip would hide whatever followed a `#` that is not one. But nothing in a
    comment carries past its newline. A quote, a `$(`, a backtick, a `<<` or a backslash
    in one used to carry its segment over the next line, which bash runs on its own:
    `ls # it's` hid an `rm` below it from both judges.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "ls # list it \\\nrm x",
            "ls # it's\nrm x",
            'ls # say "hi\nrm x',
            "ls # $(\nrm x",
            "ls # `\nrm x",
            "ls # <(\nrm x",
            "ls # <<EOF\nrm x",
            "ls # > \\\nrm x",
            "ls # $(\\\nrm x",
            "ls;# it's\nrm x",
            "(# it's\nrm x",
        ],
        ids=[
            "continuation", "single-quote", "double-quote", "substitution", "backtick",
            "process-substitution", "heredoc", "redirect-continuation", "escape-in-substitution",
            "after-semicolon", "after-paren",
        ],
    )
    def test_nothing_in_a_comment_carries_past_its_newline(self, command: str) -> None:
        p = parse(command)
        assert (p.segments[-1].program, p.segments[-1].joined_by) == ("rm", "\n")
        assert p.error is None, "the newline ended what the comment opened, as bash ends it"

    def test_at_the_end_of_the_command_it_is_unbalanced_as_ever(self) -> None:
        assert parse("ls # it's").error == "unbalanced quotes"
        assert parse("ls # $(x").error == "unterminated substitution"

    def test_the_heredoc_pending_before_it_is_still_read(self) -> None:
        segments = parse("cat <<EOF # note <<X\nbody\nEOF\nls").segments
        assert [(s.program, s.heredoc_body) for s in segments] == [("cat", "body"), ("ls", None)]

    @pytest.mark.parametrize("command", ["echo a#b \\\nrm x", "echo $# \\\nrm x", 'echo "a"#b \\\nrm x'])
    def test_a_hash_inside_a_word_is_no_comment(self, command: str) -> None:
        # So the continuation stands, and bash runs one `echo` with four arguments.
        assert [s.program for s in parse(command).segments] == ["echo"]

    def test_a_heredoc_body_after_a_pipe_goes_to_its_opener(self) -> None:
        segments = parse("curl x <<EOF |\nbody\nEOF\nsh").segments
        assert [(s.program, s.joined_by, s.heredoc_body) for s in segments] == [
            ("curl", "", "body"), ("sh", "|", None),
        ]

    def test_the_opener_need_not_be_the_last_segment(self) -> None:
        segments = parse("cat <<EOF | grep x |\nbody\nEOF\nsh").segments
        assert [(s.program, s.joined_by, s.heredoc_body) for s in segments] == [
            ("cat", "", "body"), ("grep", "|", None), ("sh", "|", None),
        ]

    def test_only_an_unquoted_or_double_quoted_backslash_continues(self) -> None:
        assert parse('echo "a\\\nb"').segments[0].words == ("echo", "ab")
        assert parse("echo 'a\\\nb'").segments[0].words == ("echo", "a\\\nb")
        # An escaped backslash, then a newline that ends the command.
        assert [(s.program, s.joined_by) for s in parse("ls \\\\\nsh").segments] == [
            ("ls", ""), ("sh", "\n"),
        ]


class TestOneScanner:
    def test_the_readonly_judge_has_no_scanner_of_its_own(self) -> None:
        """It drifted into a second copy once; one function, one place."""
        assert not hasattr(readonly_shell, "_scan_segments")
        assert readonly_shell.parse is parse
