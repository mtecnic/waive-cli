"""Assigning roles by asking, rather than by accepting a ranking whole.

Every test here drives the real prompting logic through an injected `ask`, so what is
exercised is the wizard and not a mock of it. The seed data is this network as measured:
three vLLM boxes at 262,144 / 65,536 / 163,840 context and decode speeds within 30% of
each other -- the shape where the ranking has something to say and a naive rule does not.
"""

from __future__ import annotations

import pytest

from ramp.cli.wizard import SORTS, TABLE_WIDTH, Wizard
from ramp.config.schema import ROLES
from ramp.provider.assign import suggest
from ramp.provider.cache import DiscoveryResult
from ramp.provider.endpoint import ModelInfo

BIG = "http://192.0.2.24:8000"
SMALL = "http://192.0.2.30:8000"
MID = "http://192.0.2.39:8000"

CONFIGURED = {"lan": BIG, "lan2": SMALL}


def endpoint(address: str, model: str, context: int, speed: float | None = None) -> DiscoveryResult:
    return DiscoveryResult(
        address=address,
        healthy=True,
        models=[ModelInfo(id=f"/app/models/{model}", context_window=context, owned_by="vllm")],
        server="vllm",
        tokens_per_sec={f"/app/models/{model}": speed} if speed is not None else {},
    )


def the_network() -> list[DiscoveryResult]:
    return [
        endpoint(BIG, "unsloth--Qwen3.8-27B-NVFP4", 262144, 78.7),
        endpoint(SMALL, "unsloth--Qwen3.8-27B-NVFP4", 65536, 69.5),
        endpoint(MID, "cyankiwi--Qwen3.8-27B-AWQ-INT4", 163840, 61.6),
    ]


class Script:
    """A canned operator. Records the prompts and the default each one offered.

    An answer of None means "pressed enter", which is distinct from typing the default:
    the wizard has to turn an empty string into the default itself, and a test that typed
    the number would never notice if it stopped.
    """

    def __init__(self, answers: list[str | None]) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[str, str]] = []
        self.said: list[str] = []

    def ask(self, prompt: str, default: str) -> str:
        self.asked.append((prompt.strip(), default))
        if not self.answers:
            # Falling off the end means the wizard asked more than the test expected.
            # Empty answers would quietly accept defaults forever and pass.
            raise AssertionError(f"unscripted prompt: {prompt.strip()} [{default}]")
        answer = self.answers.pop(0)
        return "" if answer is None else answer

    def say(self, line: str) -> None:
        self.said.append(str(line))


def build(answers: list[str | None]) -> tuple[Wizard, Script]:
    script = Script(answers)
    wizard = Wizard.build(the_network(), CONFIGURED, script.ask, script.say)
    assert wizard is not None
    return wizard, script


def all_enter(count: int = 40) -> list[str | None]:
    return [None] * count


class TestNumbering:
    def test_numbers_do_not_move_when_the_list_is_re_sorted(self) -> None:
        """The one that would bite silently.

        A picker that renumbers under a sort is how somebody assigns the wrong model to
        `main` and does not find out until a long run behaves oddly.
        """
        wizard, _ = build([])
        before = {c.number: c.ref for c in wizard.choices}
        orders = set()
        for key in SORTS.values():
            wizard.sort = key
            assert {c.number: c.ref for c in wizard.choices} == before
            assert {c.number for c in wizard.rows()} == set(before)
            orders.add(tuple(c.number for c in wizard.rows()))
        # And the sorts are not all the same view, or this proves nothing.
        assert len(orders) > 1

    def test_every_model_found_gets_exactly_one_number(self) -> None:
        wizard, _ = build([])
        numbers = [c.number for c in wizard.choices]
        assert numbers == sorted(numbers)
        assert len(set(numbers)) == len(numbers) == 3

    def test_sorting_by_context_puts_the_biggest_window_first(self) -> None:
        wizard, _ = build([])
        wizard.sort = "context"
        assert wizard.rows()[0].candidate.context_window == 262144

    def test_an_unbenchmarked_model_sorts_last_by_speed_not_first(self) -> None:
        """`-0` would float every unmeasured model to the top of a speed ranking."""
        network = [*the_network(), endpoint("http://192.0.2.42:8000", "aa--unmeasured", 131072)]
        script = Script([])
        wizard = Wizard.build(network, CONFIGURED, script.ask, script.say)
        assert wizard is not None
        wizard.sort = "speed"
        assert wizard.rows()[-1].name == "aa--unmeasured"

    def test_nothing_found_is_none_rather_than_an_empty_wizard(self) -> None:
        assert Wizard.build([], {}, Script([]).ask) is None
        assert Wizard.build([DiscoveryResult(address=BIG, healthy=False)], {}, Script([]).ask) is None


class TestAcceptingTheSuggestion:
    def test_all_enter_reproduces_the_ranking_exactly(self) -> None:
        """The fast path must cost no correctness."""
        wizard, _ = build(all_enter())
        chosen = wizard.run()
        ranked = suggest(the_network(), CONFIGURED)
        assert chosen == {role: ranked[role].refs for role in ROLES}

    def test_every_role_is_asked_about_in_order(self) -> None:
        wizard, script = build(all_enter())
        wizard.run()
        primaries = [d for p, d in script.asked if p.startswith("primary")]
        assert len(primaries) == len(ROLES) == 3

    def test_the_suggestion_is_shown_as_the_default(self) -> None:
        wizard, script = build(all_enter())
        wizard.run()
        ranked = suggest(the_network(), CONFIGURED)
        first_default = script.asked[0][1]
        wanted = next(c for c in wizard.choices if c.ref == ranked["main"].refs[0])
        assert first_default == str(wanted.number)

    def test_the_reason_the_ranking_gives_is_printed(self) -> None:
        wizard, script = build(all_enter())
        wizard.run()
        assert any("why the suggestion" in line for line in script.said)


class TestChoosing:
    def _other_than(self, wizard: Wizard, ref: str) -> int:
        return next(c.number for c in wizard.choices if c.ref != ref)

    def test_a_chosen_primary_displaces_the_suggestion(self) -> None:
        wizard, _ = build([])
        ranked = suggest(the_network(), CONFIGURED)
        wanted = self._other_than(wizard, ranked["main"].refs[0])
        wizard.ask = Script([str(wanted), *all_enter()]).ask
        chosen = wizard.run()
        picked = next(c for c in wizard.choices if c.number == wanted)
        assert chosen["main"][0] == picked.ref
        assert chosen["main"][0] != ranked["main"].refs[0]

    def test_a_chosen_primary_is_absent_from_its_own_backup_list(self) -> None:
        wizard, _ = build([])
        ranked = suggest(the_network(), CONFIGURED)
        wanted = self._other_than(wizard, ranked["main"].refs[0])
        wizard.ask = Script([str(wanted), *all_enter()]).ask
        chosen = wizard.run()
        assert chosen["main"].count(chosen["main"][0]) == 1

    def test_no_role_ever_lists_the_same_model_twice(self) -> None:
        wizard, _ = build(all_enter())
        for refs in wizard.run().values():
            assert len(refs) == len(set(refs))


class TestEndingAChain:
    def test_d_stops_a_chain_and_the_rest_are_absent(self) -> None:
        # main: primary enter, then d. Remaining roles accept everything.
        wizard, _ = build([None, "d", *all_enter()])
        chosen = wizard.run()
        assert len(chosen["main"]) == 1

    def test_d_on_the_second_fallback_keeps_the_first(self) -> None:
        wizard, _ = build([None, None, "d", *all_enter()])
        chosen = wizard.run()
        assert len(chosen["main"]) == 2

    def test_a_shortened_chain_does_not_shorten_the_others(self) -> None:
        wizard, _ = build([None, "d", *all_enter()])
        chosen = wizard.run()
        assert len(chosen["subagent"]) == 3
        assert len(chosen["mechanical"]) == 3


class TestDefaultChains:
    def test_every_role_falls_back_to_every_other_model(self) -> None:
        """The `mechanical`-with-a-chain-of-one regression, re-asserted here.

        Narrowing the pool to choose a primary must never narrow what the role may fall
        back to.
        """
        wizard, _ = build(all_enter())
        chosen = wizard.run()
        every = {c.ref for c in wizard.choices}
        for role in ROLES:
            assert set(chosen[role]) == every, role


class TestBadAnswers:
    def test_a_number_that_is_not_on_the_list_re_asks(self) -> None:
        wizard, script = build(["99", *all_enter()])
        chosen = wizard.run()
        assert any("pick one of" in line for line in script.said)
        # And having re-asked, it still ends up with the suggestion.
        assert chosen["main"] == suggest(the_network(), CONFIGURED)["main"].refs

    def test_a_non_number_re_asks_rather_than_crashing(self) -> None:
        wizard, script = build(["banana", *all_enter()])
        wizard.run()
        assert any("pick one of" in line for line in script.said)

    def test_a_wrong_answer_is_never_silently_taken_as_the_default(self) -> None:
        """Someone who typed 7 meant something by it."""
        wizard, script = build(["7", *all_enter()])
        wizard.run()
        prompts = [p for p, _ in script.asked]
        assert sum(1 for p in prompts if p.startswith("primary")) == len(ROLES) + 1

    def test_a_fallback_may_not_be_a_model_already_taken(self) -> None:
        wizard, _ = build([])
        first = wizard.choices[0].number
        # Ask for the same model twice: the second attempt is not on the allowed list.
        script = Script([str(first), str(first), "d", *all_enter()])
        wizard.ask, wizard.say = script.ask, script.say
        chosen = wizard.run()
        assert any("pick one of" in line for line in script.said)
        assert len(chosen["main"]) == 1


class TestSorting:
    def test_a_sort_key_at_a_prompt_re_sorts_and_asks_again(self) -> None:
        wizard, script = build(["c", *all_enter()])
        wizard.run()
        assert wizard.sort == "context"
        prompts = [p for p, _ in script.asked]
        assert sum(1 for p in prompts if p.startswith("primary")) == len(ROLES) + 1

    def test_sorting_does_not_change_what_enter_selects(self) -> None:
        plain, _ = build(all_enter())
        sorted_first, _ = build(["s", *all_enter()])
        assert plain.run() == sorted_first.run()


class TestRendering:
    def test_every_model_appears_with_its_number(self) -> None:
        wizard, _ = build([])
        text = "\n".join(wizard.render())
        for choice in wizard.choices:
            assert choice.name in text
        assert "262,144" in text

    def test_a_name_too_wide_keeps_both_ends(self) -> None:
        """The tail is the half that distinguishes two quantisations of one model."""
        network = [
            endpoint(MID, "cyankiwi--Qwen3.8-27B-AWQ-INT4-extra", 163840, 61.6),
            endpoint(BIG, "cyankiwi--Qwen3.8-27B-AWQ-INT8-extra", 262144, 78.7),
        ]
        script = Script([])
        wizard = Wizard.build(network, CONFIGURED, script.ask, script.say)
        assert wizard is not None
        rows = [line for line in wizard.render() if "cyankiwi" in line]
        assert len(rows) == 2
        # Elided, and still telling the two apart.
        assert "\u2026" in rows[0]
        assert rows[0] != rows[1]
        assert any("INT4" in row for row in rows)
        assert any("INT8" in row for row in rows)

    def test_the_short_name_is_shown_not_the_vllm_path(self) -> None:
        wizard, _ = build([])
        assert "/app/models/" not in "\n".join(wizard.render())


@pytest.mark.parametrize("role", ROLES)
def test_the_written_tree_is_what_role_chain_reads_back(role: str, tmp_path) -> None:
    """The tree the wizard produces has to survive a round trip through the config."""
    import yaml

    from ramp.config.schema import Config
    from ramp.config.write import set_block

    wizard, _ = build(all_enter())
    chosen = wizard.run()

    path = tmp_path / "config.yaml"
    path.write_text("# a comment that must survive\nmodel:\n  reasoning: hybrid\n")
    set_block(path, "model", "roles", chosen)

    assert "# a comment that must survive" in path.read_text()
    config = Config(**yaml.safe_load(path.read_text()))
    assert config.model.role_chain(role) == chosen[role]


class TestBelowTheFloor:
    """A model the ranking refuses is still offered, and says so.

    `suggest()` drops anything under `MIN_USABLE_CONTEXT`, and `scan --auto` prints those
    under "not assigned" so they are not mistaken for undiscovered. The wizard lists
    everything found, so the same fact has to reach the operator as a mark on the row --
    unmarked, in a column of peers, it gets picked by accident.
    """

    def _tiny(self) -> list[DiscoveryResult]:
        return [*the_network(), endpoint("http://192.0.2.50:8000", "zz--tiny", 8192, 90.0)]

    def test_it_is_listed_and_marked(self) -> None:
        script = Script([])
        wizard = Wizard.build(self._tiny(), CONFIGURED, script.ask, script.say)
        assert wizard is not None
        rendered = wizard.render()
        tiny = next(c for c in wizard.choices if c.name == "zz--tiny")
        row = next(line for line in rendered if "zz--tiny" in line)
        assert row.startswith(f"  {tiny.number:>2}!")
        assert any("below the" in line for line in rendered)
        # And an unflagged row carries no mark, or the mark says nothing.
        assert all("!" not in line for line in rendered if "NVFP4" in line)

    def test_the_ranking_still_does_not_choose_it(self) -> None:
        script = Script(all_enter())
        wizard = Wizard.build(self._tiny(), CONFIGURED, script.ask, script.say)
        assert wizard is not None
        chosen = wizard.run()
        for role in ROLES:
            assert "zz--tiny" not in chosen[role][0]

    def test_but_it_can_be_chosen_deliberately(self) -> None:
        script = Script([])
        wizard = Wizard.build(self._tiny(), CONFIGURED, script.ask, script.say)
        assert wizard is not None
        tiny = next(c for c in wizard.choices if c.name == "zz--tiny")
        wizard.ask = Script([str(tiny.number), *all_enter()]).ask
        assert wizard.run()["main"][0] == tiny.ref


class TestItSurvivesRich:
    """Two failures with one cause: the wizard writes plain text, `scan` prints it via Rich.

    Both were live bugs, reported as "the numbers aren't listed next to them or in order".
    Neither is visible in a unit test that captures strings, so both are asserted on the
    strings themselves -- the width budget and the absence of markup.
    """

    def test_no_line_is_wider_than_the_width_budget(self) -> None:
        """A row wider than the terminal wraps, and a wrapped row is an unreadable table."""
        long_name = "vendor--Some-Extremely-Long-Model-Name-That-Will-Not-Fit-At-All"
        network = [
            *the_network(),
            endpoint("http://192.0.2.111:8000", long_name, 131072, 70.0),
        ]
        script = Script([])
        wizard = Wizard.build(network, CONFIGURED, script.ask, script.say)
        assert wizard is not None
        for sort in SORTS.values():
            wizard.sort = sort
            for line in wizard.render():
                assert len(line.rstrip("\n")) <= TABLE_WIDTH, line

    def test_nothing_rendered_looks_like_rich_markup(self) -> None:
        """`[n]ame` printed through `console.print` comes out as `ame`, silently.

        Rich parses a bracketed token as a style and drops it when the style is unknown.
        The sort hints were lost that way for a whole live run.
        """
        wizard, _ = build([])
        for line in wizard.render():
            assert "[" not in line, line
        # And the hints are actually present, so this test cannot pass by rendering nothing.
        hints = "\n".join(wizard.render())
        for key, name in SORTS.items():
            assert f"{key}={name}" in hints

    def test_the_re_ask_line_is_markup_free_too(self) -> None:
        wizard, script = build(["99", *all_enter()])
        wizard.run()
        warning = next(line for line in script.said if "pick one of" in line)
        assert "[" not in warning


class TestThePromptNamesTheModel:
    def test_a_default_says_which_model_it_means(self) -> None:
        """A bare `(3)` is a lookup several rows away, on the prompt where being wrong costs
        the most. Naming the model makes enter a decision rather than a guess."""
        wizard, script = build(all_enter())
        wizard.run()
        for prompt, default in script.asked:
            wanted = next(c for c in wizard.choices if str(c.number) == default)
            assert wanted.name in prompt
            assert wanted.candidate.provider in prompt

    def test_the_number_in_the_prompt_is_the_number_in_the_table(self) -> None:
        wizard, script = build(all_enter())
        wizard.run()
        for prompt, default in script.asked:
            assert f"({default} = " in prompt
