"""One parse of a shell command, shared by every judge.

The read-only classifier used to own a scanner that refused as it went. The risk
classifier needs to see the whole command, so the scan became a parse that records
structure and never refuses. These tests pin what it records; the corpus tests in
`test_readonly_shell.py` pin that the read-only judge still says exactly what it did.
"""

from __future__ import annotations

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


class TestOneScanner:
    def test_the_readonly_judge_has_no_scanner_of_its_own(self) -> None:
        """It drifted into a second copy once; one function, one place."""
        assert not hasattr(readonly_shell, "_scan_segments")
        assert readonly_shell.parse is parse
