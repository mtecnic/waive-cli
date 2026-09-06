"""Naming what the model is doing, from the reasoning it emits.

The rules here were derived from 800 real traces and 20,671 sentences in the archive,
not invented, because a classifier that guesses tells the user something false about a
process they cannot otherwise see. `classify` returning None is the ordinary case.

When a label looks wrong on screen, the fix is to add that sentence to this file with
the phase it should have had, then adjust the rule until this is green again.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ramp.tui.phases import (
    HOLD_SECONDS,
    MAX_BUFFER,
    NEUTRAL,
    PHRASES,
    Phase,
    PhaseTracker,
    classify,
)

CORPUS = json.loads(
    (Path(__file__).parent / "fixtures" / "reasoning_corpus.json").read_text()
)["sentences"]


class TestItNamesStatedIntent:
    @pytest.mark.parametrize(
        "sentence,phase",
        [
            ("Wait — TS 7.0!", Phase.RECONSIDERING),
            ("Actually, rereading the system prompt, that is not what it says.", Phase.RECONSIDERING),
            ("Hmm, but in the fallback path the direction is already noise-based.", Phase.RECONSIDERING),
            ("Let me count the categories:", Phase.VERIFYING),
            ("Let me check whether /ramp already exists.", Phase.VERIFYING),
            ("Let me re-read the spec lines 94-108 for the retry rule.", Phase.READING),
            ("Let me look at the directory listing to see what else is there.", Phase.READING),
            ("I'll implement `applyBackoff(state, input, dt)` in client.ts:", Phase.DRAFTING),
            ("Let's write the file.", Phase.DRAFTING),
            ("Let me think about the ordering before I touch anything.", Phase.DELIBERATING),
            ("the user explicitly asked me to track steps with the todo tool", Phase.RECALLING),
            ("So the fix is to close the socket before the loop shuts down.", Phase.CONCLUDING),
        ],
    )
    def test_real_sentences_land_on_the_right_phase(
        self, sentence: str, phase: Phase
    ) -> None:
        assert classify(sentence) is phase


class TestItRefusesToGuess:
    """Every one of these was a live false positive during development. They are the
    regression guards for 'match stated intent, never topic'."""

    @pytest.mark.parametrize(
        "sentence",
        [
            # `i'?ll` matched the "ill" inside "will" until a word boundary was added.
            "This will make it easier for me to write the doc.",
            "The build will fix itself once the cache clears.",
            "It will run the tests when I push.",
            # A dropped topic rule read this as weighing options; it is concluding.
            "Either way, I set it to 150, and the server confirmed success.",
            # Matched a stray "rather than".
            "`count_tokens` returns None when unsupported, rather than pretending.",
            # Prose the model was drafting, not thinking.
            "Studying sorting algorithms is really about studying tradeoffs.",
            # Too short to be a thought.
            "Right.",
            "OK so.",
        ],
    )
    def test_these_say_nothing(self, sentence: str) -> None:
        assert classify(sentence) is None

    def test_code_bearing_sentences_are_not_special_cased(self) -> None:
        """14.7% of reasoning sentences contain code, but only 52 of 20,671 also match
        an intent rule -- and those are labelled correctly, so filtering code would only
        remove right answers."""
        assert classify("I'll add `updateStorms(storms: {lat, lon}[])` and draw a swirl.") is (
            Phase.DRAFTING
        )
        assert classify("export function wrapLonDeltaDeg(a: number, b: number) {") is None


class TestAgainstTheRealCorpus:
    """Sentences sampled at random from the archive -- not chosen to flatter -- then
    filtered of anything naming a machine, project or person."""

    def test_coverage_stays_in_a_readable_band(self) -> None:
        """A floor catches rules that have stopped matching; a ceiling catches one that
        has grown greedy. At ~13% and a median 1.4 sentences/sec, the label changes
        about every five seconds, which is a pace a person can read."""
        labelled = sum(1 for s in CORPUS if classify(s) is not None)
        share = labelled / len(CORPUS)

        assert 0.08 <= share <= 0.25, f"{share:.1%} of the corpus was labelled"

    def test_no_sentence_raises(self) -> None:
        for sentence in CORPUS:
            classify(sentence)


class TestTheVocabulary:
    def test_every_phase_has_a_phrase(self) -> None:
        for phase in Phase:
            assert phase in PHRASES, f"{phase} would raise on screen"

    def test_the_house_style_holds(self) -> None:
        """Lowercase, present participle, trailing ellipsis -- matching lane.CHARMS."""
        for phrase in [*PHRASES.values(), NEUTRAL]:
            assert phrase == phrase.lower()
            assert phrase.endswith("…")
            assert len(phrase) <= 26, f"{phrase!r} will crowd the line"


class TestStreaming:
    def test_a_sentence_split_across_deltas_still_counts_once(self) -> None:
        tracker = PhaseTracker()
        for chunk in ("Let me ", "che", "ck the con", "fig file. "):
            tracker.feed(chunk, 0.0)

        assert tracker.phase is Phase.VERIFYING
        assert tracker.thoughts == 1

    def test_reasoning_without_punctuation_still_flushes(self) -> None:
        """Reasoning runs on without terminal punctuation often enough to matter, and an
        unbounded buffer is how the old display became quadratic."""
        tracker = PhaseTracker()
        tracker.feed("word " * (MAX_BUFFER // 3), 0.0)

        assert tracker.thoughts >= 1

    def test_the_work_per_delta_does_not_grow_with_the_turn(self) -> None:
        """The display this replaces re-split the whole accumulated reasoning on every
        token; on a 74,000-character trace the last tokens each re-split 74KB."""
        tracker = PhaseTracker()
        for _ in range(4000):
            tracker.feed("some more reasoning text ", 0.0)

        assert len(tracker._buffer) <= MAX_BUFFER + 25


class TestTheLabelHolds:
    def test_it_starts_neutral(self) -> None:
        assert PhaseTracker().label(0.0) == NEUTRAL

    def test_a_phase_holds_between_intents(self) -> None:
        """Intent sentences are ~5s apart; snapping back between them would flicker."""
        tracker = PhaseTracker()
        tracker.feed("Let me check the config. ", 100.0)

        assert tracker.label(100.0) == PHRASES[Phase.VERIFYING]
        assert tracker.label(100.0 + HOLD_SECONDS - 0.1) == PHRASES[Phase.VERIFYING]

    def test_a_stale_phase_lapses_rather_than_lying(self) -> None:
        tracker = PhaseTracker()
        tracker.feed("Let me check the config. ", 100.0)

        assert tracker.label(100.0 + HOLD_SECONDS + 0.1) == NEUTRAL

    def test_a_new_intent_replaces_the_old_one(self) -> None:
        tracker = PhaseTracker()
        tracker.feed("Let me check the config. ", 100.0)
        tracker.feed("Wait — that is the wrong file. ", 102.0)

        assert tracker.label(102.0) == PHRASES[Phase.RECONSIDERING]

    def test_unlabelled_thoughts_do_not_disturb_the_label(self) -> None:
        tracker = PhaseTracker()
        tracker.feed("Let me check the config. ", 100.0)
        tracker.feed("The value is 42 and the default is 7. ", 101.0)

        assert tracker.label(101.0) == PHRASES[Phase.VERIFYING]
        assert tracker.thoughts == 2
