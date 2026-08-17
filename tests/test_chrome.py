"""The visual chrome: theme, session card, status split, marks.

Most of this asserts things that are only observable once rendered. Every TUI bug of
consequence in this repo was invisible in the source -- an invisible prompt, a palette
in which nothing was actually grey, a spacing rule overridden by every widget below it --
so these tests read pixels and resolved styles rather than the strings that produced them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.session import events as ev
from ramp.tui.app import RampApp, _shorten
from ramp.tui.theme import MARKS, RAMP_THEME, mark, pill, resolve
from ramp.tui.widgets import SessionCard

# Codepoints with wide font coverage. The mockup's per-skill Nerd Font icons live in the
# Private Use Area, where `fc-list :charset=E0B0` returns zero fonts on this machine --
# they would render as replacement boxes.
PRIVATE_USE = range(0xE000, 0xF9000)


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


class TestMarks:
    def test_no_mark_needs_a_font_you_do_not_have(self) -> None:
        """The whole reason these are geometric shapes and not icons."""
        for name, glyph in MARKS.items():
            assert ord(glyph) not in PRIVATE_USE, f"{name} uses a Nerd Font codepoint"

    def test_an_unknown_category_still_renders_something(self) -> None:
        assert mark("no-such-category") == "·"


class TestTheme:
    def test_the_theme_is_registered_and_active(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        assert app.theme == "ramp"

    async def test_the_background_is_actually_painted(self, runtime: Runtime) -> None:
        """A theme that is registered but not applied looks identical in the source."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            # get_style_at hands back a *rich* Style, so the attribute is bgcolor.
            style = app.screen.get_style_at(0, 0)
            assert style.bgcolor is not None
            assert style.bgcolor.triplet is not None
            assert style.bgcolor.triplet.hex.lower() == RAMP_THEME.background

    async def test_the_greys_blend_against_the_new_surface(self, runtime: Runtime) -> None:
        """resolve() blends against `surface`. Setting the background in CSS instead of
        the theme would leave muted and faint blended against the old ground."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            variables = app.get_css_variables()
            for role in ("ramp-muted", "ramp-faint", "ramp-ink"):
                assert variables[role].startswith("#"), f"{role} did not resolve"
            assert variables["ramp-muted"] < variables["ramp-text"]

    def test_every_role_resolves_under_the_ramp_palette(self) -> None:
        base = {
            "foreground": RAMP_THEME.foreground,
            "background": RAMP_THEME.background,
            "surface": RAMP_THEME.surface,
            "primary": RAMP_THEME.primary,
            "success": RAMP_THEME.success,
            "error": RAMP_THEME.error,
            "warning": RAMP_THEME.warning,
        }
        for role, value in resolve(base).items():
            assert value.startswith("#"), f"{role} -> {value}"


class TestPill:
    def test_the_shoulders_are_inside_the_tag(self) -> None:
        """CSS padding is painted with the widget's background, so a padded pill gets
        the wrong colour down its sides. The spaces have to be in the markup."""
        assert pill("accent", "NORMAL") == "[$ramp-ink on $ramp-accent] NORMAL [/]"

    async def test_the_background_is_really_filled(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(60, 10)) as pilot:
            await pilot.pause()
            app._busy = True
            app.refresh_status()
            await pilot.pause()

            from ramp.tui.app import StatusBar

            row = app.query_one(StatusBar).region.y
            backgrounds = {
                app.screen.get_style_at(x, row).bgcolor.triplet.hex.lower()
                for x in range(3, 12)
                if app.screen.get_style_at(x, row).bgcolor is not None
                and app.screen.get_style_at(x, row).bgcolor.triplet is not None
            }
            assert RAMP_THEME.primary in backgrounds, (
                f"the working pill is not painted in the accent colour; saw {backgrounds}"
            )


class TestSessionCard:
    async def test_it_reports_counts_not_an_inventory(self, runtime: Runtime) -> None:
        """It used to comma-join every skill name -- forty of them, over two full-width
        wrapped lines, before the first prompt."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.SessionReady("s", tools=18, skill_count=40))
            await pilot.pause()

            text = list(app.query(SessionCard))[-1].card_text
            assert "18 tools" in text
            assert "40 skills" in text
            assert "systematic-debugging" not in text

    async def test_the_border_and_title_render(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(90, 12)) as pilot:
            await pilot.pause()
            card = list(app.query(SessionCard))[-1]
            assert card.styles.border_top[0] == "round"
            assert "session" in str(card.border_title)


class TestTitleTrimming:
    def test_a_short_path_is_left_alone(self) -> None:
        assert _shorten(Path.home() / "dev" / "ramp") == "~/dev/ramp"

    def test_a_long_path_keeps_its_tail(self) -> None:
        """The border truncates from the right, so a long path would otherwise eat the
        session id sitting beside it."""
        long = Path("/very/deeply/nested/build/output/artifacts/project/workspace/here")
        trimmed = _shorten(long, limit=30)

        assert len(trimmed) <= 34
        assert trimmed.endswith("here"), "the identifying end must survive"
        assert trimmed.startswith("...")


class TestSkillColumns:
    def test_columns_follow_the_width(self) -> None:
        from ramp.tui.commands import _skill_columns

        class Fake:
            def __init__(self, name: str) -> None:
                self.name = name

        skills = [Fake(f"skill-{i:02d}") for i in range(20)]
        wide = _skill_columns(skills, 200)
        narrow = _skill_columns(skills, 40)

        assert len(wide) < len(narrow), "a wider terminal should need fewer rows"
        assert all(len(line) <= 200 for line in wide)
        assert all(len(line) <= 44 for line in narrow)

    def test_every_skill_appears_exactly_once(self) -> None:
        from ramp.tui.commands import _skill_columns

        class Fake:
            def __init__(self, name: str) -> None:
                self.name = name

        names = [f"skill-{i:02d}" for i in range(37)]
        rendered = " ".join(_skill_columns([Fake(n) for n in names], 120))
        for name in names:
            assert rendered.count(name) == 1
