"""A goal or `--until` run keeps one loop detector across its turns."""

from __future__ import annotations

from types import SimpleNamespace

from ramp.agent.doom_loop import DoomLoopDetector
from ramp.agent.loop import persistent_doom

FAIL = "Exit code: 1\nFAILED tests/test_x.py::test_y - AssertionError"


def one_failing_turn(doom: DoomLoopDetector) -> object:
    doom.new_turn()
    return doom.record_outcome("terminal", {"command": "pytest -q"}, FAIL, is_error=True)


def test_the_same_failure_in_every_turn_is_noticed() -> None:
    """Each goal turn ran pytest once and failed the same way. A detector per turn
    saw one failure each time and never spoke."""
    doom = DoomLoopDetector()
    advice = [one_failing_turn(doom) for _ in range(doom.first_threshold)]
    assert advice[-1] is not None
    assert all(a is None for a in advice[:-1])


def test_a_fresh_detector_per_turn_never_would() -> None:
    advice = [one_failing_turn(DoomLoopDetector()) for _ in range(5)]
    assert all(a is None for a in advice)


def test_new_turn_clears_the_call_window() -> None:
    doom = DoomLoopDetector()
    for _ in range(doom.first_threshold - 1):
        assert doom.record("read_file", {"path": "a.py"}) is None
    doom.new_turn()
    assert doom.record("read_file", {"path": "a.py"}) is None, "a new prompt is a new plan"


def test_persistent_doom_scopes_the_shared_detector() -> None:
    loop = SimpleNamespace(doom=None, doom_thresholds=(3, 5, 8), doom_window=8)
    with persistent_doom(loop):  # type: ignore[arg-type]
        shared = loop.doom
        assert isinstance(shared, DoomLoopDetector)
    assert loop.doom is None
    with persistent_doom(None):
        pass
