"""A refusal is read by something that will act on it, so it has to say what to do.

Every message here used to state a fact and stop: `no terminal is available in this
context`, `memory is not available here`. True, and no help -- nothing in them says the
service will *still* be missing next turn, so the model's reasonable next move is to try
again. That shape is what ends sessions: on 2026-09-11 a planning run spent five turns on
five different refusals and finished with no plan, and a later one re-sent the same call
twelve times against `title: Field required`.

The rule this pins: a refusal for something the model cannot change must say it will not
change, and point at what is still available.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.config.schema import Config, PermissionConfig
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def registry() -> ToolRegistry:
    r = ToolRegistry()
    r.discover()
    return r


def bare(workspace: Path) -> ToolContext:
    """A context with none of the optional services wired -- the situation each of
    these tools refuses in."""
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        config=Config(),
    )


#: (tool, arguments) pairs that reach an "unavailable" refusal with nothing wired.
UNAVAILABLE = [
    ("terminal", {"command": "ls"}),
    ("process", {"action": "list"}),
    ("todo", {"action": "show"}),
    ("session_search", {"query": "anything"}),
    ("skill", {"action": "list"}),
    ("memory", {"action": "show"}),
]

#: Phrases that make a refusal actionable: it will not change, or here is another way.
PERMANENCE = ("will not", "none will", "there will not be", "not become")

#: A refusal has to end by pointing somewhere, however modestly.
DIRECTION = ("instead", "carry on", "proceed", "work from", "rather than retrying")


class TestAnUnavailableServiceSaysSo:
    @pytest.mark.parametrize("name,args", UNAVAILABLE)
    async def test_the_refusal_says_it_is_not_coming_back(
        self, registry: ToolRegistry, tmp_path: Path, name: str, args: dict[str, object]
    ) -> None:
        result = await registry.execute(name, args, bare(tmp_path))
        assert result.is_error, f"{name} was expected to refuse with nothing wired"
        assert any(phrase in result.content for phrase in PERMANENCE), result.content

    @pytest.mark.parametrize("name,args", UNAVAILABLE)
    async def test_the_refusal_says_what_to_do_instead(
        self, registry: ToolRegistry, tmp_path: Path, name: str, args: dict[str, object]
    ) -> None:
        """Not a style rule. A refusal with no way forward is how one live session
        reached `strings /usr/bin/node` after 26 attempts to read a version number."""
        result = await registry.execute(name, args, bare(tmp_path))
        assert any(phrase in result.content for phrase in DIRECTION), result.content


class TestWhatCanBeAbsorbedIsNotRefused:
    """The second most common `invalid_arguments` error in the store was a model asking
    `search_files` for more context lines than the ceiling allowed -- 19 of them, after
    the ceiling had already been raised once for exactly that reason.

    The ceiling's own argument finishes it: the result is bounded by `max_result_chars`
    whatever the context setting, so honouring an over-ask costs nothing and refusing it
    costs a round trip.
    """

    def test_an_over_asked_context_is_clamped(self) -> None:
        from ramp.tool.builtin.search_files import MAX_CONTEXT, SearchInput

        assert SearchInput(pattern="x", context=500).context == MAX_CONTEXT

    def test_a_reasonable_context_is_untouched(self) -> None:
        from ramp.tool.builtin.search_files import SearchInput

        assert SearchInput(pattern="x", context=3).context == 3

    def test_the_schema_still_states_the_ceiling(self) -> None:
        """Clamping silently would be worse than refusing: the model has to know what it
        will actually get."""
        from ramp.tool.builtin.search_files import MAX_CONTEXT, SearchInput

        described = SearchInput.model_fields["context"].description or ""
        assert str(MAX_CONTEXT) in described

    def test_a_negative_context_is_still_refused(self) -> None:
        """Clamping is for over-asking, not for nonsense."""
        import pydantic
        import pytest as _pytest

        from ramp.tool.builtin.search_files import SearchInput

        with _pytest.raises(pydantic.ValidationError):
            SearchInput(pattern="x", context=-1)
