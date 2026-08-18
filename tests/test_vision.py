"""Attaching images to a turn.

The model is multimodal -- verified against the LAN endpoint, which named the colour of a
test PNG -- so the interesting question is not whether an image can be sent but whether
sending one damages anything on the way past. Three things could: the SQLite `content`
column, which is TEXT and would raise on a list; the `messages_fts` index, which would
happily full-text index a base64 blob; and the reasoning budget, which a picture eats
whole unless thinking is turned off.

So most of what follows checks that a base64 blob appears in exactly one place -- the
request body -- and nowhere else.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from ramp.context.references import MAX_IMAGES, expand
from ramp.session.images import MARKER, MAX_BYTES, attach, is_image, marker_for
from ramp.session.message import Role
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

# A 1x1 red PNG. Small enough to inline, real enough that a decoder accepts it.
RED_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture
def shot(workspace: Path) -> Path:
    path = workspace / "shot.png"
    path.write_bytes(RED_PNG)
    return path


def user(text: str) -> list[dict[str, object]]:
    return [{"role": "user", "content": text}]


class TestWhatCountsAsAnImage:
    @pytest.mark.parametrize("name", ["a.png", "a.PNG", "a.jpg", "a.jpeg", "a.webp", "a.gif"])
    def test_the_usual_suffixes(self, name: str) -> None:
        assert is_image(Path(name))

    @pytest.mark.parametrize("name", ["a.py", "a.svg", "a.pdf", "a.txt", "png"])
    def test_and_nothing_else(self, name: str) -> None:
        """`.svg` is markup -- it is more useful read as text, and the endpoint would
        reject it as an image anyway."""
        assert not is_image(Path(name))


class TestReferenceExpansion:
    def test_an_image_becomes_a_marker_not_a_file_block(
        self, workspace: Path, shot: Path
    ) -> None:
        """It used to be dropped by the binary check without even being recorded, so
        `@shot.png` sat in the prompt meaning nothing."""
        result = expand("what is in @shot.png", workspace)

        assert result.images == ["shot.png"]
        assert result.included == [], "an image is not a text block"
        assert "<referenced-files>" not in result.prompt
        assert marker_for(shot.resolve()) in result.prompt

    def test_the_marker_carries_an_absolute_path(self, workspace: Path, shot: Path) -> None:
        """Attachment happens at send time, where there is no workdir to resolve against."""
        match = MARKER.search(expand("@shot.png", workspace).prompt)

        assert match is not None
        assert Path(match.group("path")).is_absolute()
        assert Path(match.group("path")).read_bytes() == RED_PNG

    def test_text_and_images_travel_together(self, workspace: Path, shot: Path) -> None:
        (workspace / "notes.md").write_text("some notes")
        result = expand("compare @notes.md with @shot.png", workspace)

        assert result.included == ["notes.md"]
        assert result.images == ["shot.png"]
        assert "some notes" in result.prompt
        assert MARKER.search(result.prompt) is not None

    def test_a_missing_image_is_reported_as_missing(self, workspace: Path) -> None:
        result = expand("look at @gone.png", workspace)

        assert result.images == []
        assert result.missing == ["gone.png"]

    def test_a_directory_of_screenshots_is_capped(self, workspace: Path) -> None:
        """900 prompt tokens each. A handful is fine; a folder is a mistake."""
        for i in range(MAX_IMAGES + 3):
            (workspace / f"s{i}.png").write_bytes(RED_PNG)
        refs = " ".join(f"@s{i}.png" for i in range(MAX_IMAGES + 3))

        result = expand(refs, workspace)

        assert len(result.images) == MAX_IMAGES
        assert len(MARKER.findall(result.prompt)) == MAX_IMAGES

    def test_prose_mentioning_a_png_attaches_nothing(self, workspace: Path) -> None:
        assert expand("the file shot.png is broken", workspace).images == []


class TestAttachment:
    def test_a_marker_becomes_an_image_part(self, shot: Path) -> None:
        messages, count = attach(user(f"what is this\n{marker_for(shot)}"))

        assert count == 1
        parts = messages[0]["content"]
        assert isinstance(parts, list)
        assert parts[0]["type"] == "text"
        assert "what is this" in parts[0]["text"]
        assert "shot.png" in parts[0]["text"], "the model must know which @ this was"
        assert parts[1]["type"] == "image_url"
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")

    def test_the_bytes_that_arrive_are_the_bytes_on_disk(self, shot: Path) -> None:
        messages, _ = attach(user(marker_for(shot)))
        url = messages[0]["content"][1]["image_url"]["url"]  # type: ignore[index]

        assert base64.b64decode(url.split(",", 1)[1]) == RED_PNG

    def test_a_message_with_no_marker_is_returned_untouched(self) -> None:
        original = user("no pictures here")
        messages, count = attach(original)

        assert count == 0
        assert messages[0] is original[0], "it should not even be copied"

    def test_several_images_all_attach(self, workspace: Path) -> None:
        one, two = workspace / "a.png", workspace / "b.png"
        one.write_bytes(RED_PNG)
        two.write_bytes(RED_PNG)

        messages, count = attach(user(f"{marker_for(one)}\n{marker_for(two)}"))

        assert count == 2
        assert sum(1 for p in messages[0]["content"] if p["type"] == "image_url") == 2  # type: ignore[index,union-attr]

    def test_a_bare_image_gets_a_text_part_anyway(self, shot: Path) -> None:
        """Some endpoints reject a parts list with no text in it."""
        messages, _ = attach(user(marker_for(shot)))
        parts = messages[0]["content"]

        assert isinstance(parts, list)
        assert parts[0]["type"] == "text"
        assert parts[0]["text"].strip()

    def test_only_user_messages_are_scanned(self, shot: Path) -> None:
        """An assistant that quotes a marker back is describing, not attaching."""
        messages, count = attach(
            [{"role": "assistant", "content": f"I saw {marker_for(shot)}"}]
        )

        assert count == 0
        assert isinstance(messages[0]["content"], str)

    def test_the_text_part_names_the_file(self, shot: Path) -> None:
        """Live, with the marker stripped entirely, the model described a screenshot
        accurately and then apologised for having been unable to open it -- it saw the
        image but could not connect it to the `@` the user had typed."""
        messages, _ = attach(user(f"what is in this\n{marker_for(shot)}"))
        text = messages[0]["content"][0]["text"]  # type: ignore[index]

        assert "shot.png" in text
        assert "attached" in text

    def test_an_already_converted_message_passes_through(self, shot: Path) -> None:
        """attach() runs on every iteration of a turn; it must be idempotent."""
        once, _ = attach(user(f"look\n{marker_for(shot)}"))
        twice, count = attach(once)

        assert count == 0
        assert twice == once


class TestWhenTheImageCannotBeRead:
    """Failures keep the marker text, so the model can see that something was meant to
    be attached and say so, rather than confidently answering about a picture it never
    received."""

    def test_a_deleted_image_leaves_the_text_alone(self, workspace: Path) -> None:
        messages, count = attach(user(f"look\n{marker_for(workspace / 'gone.png')}"))

        assert count == 0
        assert messages[0]["content"] == f"look\n{marker_for(workspace / 'gone.png')}"

    def test_an_oversized_image_is_refused(self, workspace: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        import ramp.session.images as images

        monkeypatch.setattr(images, "MAX_BYTES", 10)
        monkeypatch.setattr(images, "_cache", {})
        big = workspace / "big.png"
        big.write_bytes(RED_PNG)

        assert MAX_BYTES > 10, "the real cap should be generous"
        assert attach(user(marker_for(big)))[1] == 0

    def test_one_bad_image_does_not_lose_a_good_one(self, workspace: Path, shot: Path) -> None:
        messages, count = attach(
            user(f"{marker_for(shot)}\n{marker_for(workspace / 'gone.png')}")
        )

        assert count == 1
        assert isinstance(messages[0]["content"], list)


class TestTheCache:
    def test_an_edited_image_re_encodes(self, workspace: Path) -> None:
        """Keyed on mtime and size, so a screenshot overwritten in place is not served
        stale from the previous call."""
        import os

        path = workspace / "shot.png"
        path.write_bytes(RED_PNG)
        first = attach(user(marker_for(path)))[0][0]["content"][1]["image_url"]["url"]  # type: ignore[index]

        path.write_bytes(RED_PNG + b"\x00trailing")
        os.utime(path, (0, 0))
        second = attach(user(marker_for(path)))[0][0]["content"][1]["image_url"]["url"]  # type: ignore[index]

        assert first != second


class TestTheWholeWayThrough:
    """The base64 blob must appear in the request body and nowhere else."""

    async def test_the_request_carries_parts_and_the_database_carries_a_string(
        self, harness, shot: Path
    ) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(text_turn("It is red."))

        await run_turn(store, build(provider), f"what colour is this\n{marker_for(shot)}")

        sent = provider.requests[0]["messages"][-1]
        assert isinstance(sent["content"], list), "the model never saw an image"
        assert sent["content"][1]["image_url"]["url"].startswith("data:image/png")

        stored = await store.get_messages("s1")
        prompt = next(m for m in stored if m.role is Role.USER)
        assert isinstance(prompt.content, str), "a list would raise InterfaceError"
        assert "base64" not in prompt.content
        assert marker_for(shot) in prompt.content

    async def test_search_indexes_the_path_not_the_pixels(self, harness, shot: Path) -> None:  # type: ignore[no-untyped-def]
        """messages_fts triggers index `content` verbatim; a blob in there would bloat
        the index and make every session_search hit noise."""
        store, build, _ = harness
        provider = ScriptedProvider(text_turn("It is red."))

        await run_turn(store, build(provider), f"what colour\n{marker_for(shot)}")

        assert await store.search("shot.png"), "the marker should still be findable"
        assert not await store.search("iVBORw0KGgo"), "base64 reached the index"

    async def test_thinking_is_disabled_on_an_image_turn(self, harness, shot: Path) -> None:  # type: ignore[no-untyped-def]
        """Shown a picture, a reasoning model spends its whole budget deliberating and
        returns content: null -- the same trap that made next-prompt suggestions come
        back empty."""
        store, build, _ = harness
        provider = ScriptedProvider(text_turn("It is red."))

        await run_turn(store, build(provider), f"look\n{marker_for(shot)}")

        assert provider.requests[0]["chat_template_kwargs"] == {"enable_thinking": False}

    async def test_a_normal_turn_still_thinks(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(text_turn("Hello"))

        await run_turn(store, build(provider), "hi")

        assert "chat_template_kwargs" not in provider.requests[0]

    async def test_the_image_re_attaches_on_every_iteration(self, harness, shot: Path) -> None:  # type: ignore[no-untyped-def]
        """History is re-read from the store each time round the loop, so an image
        attached only in memory would vanish after the first tool call."""
        store, build, _ = harness
        provider = ScriptedProvider(
            tool_turn(("c1", "list_dir", {"path": "."})),
            text_turn("It is red."),
        )

        await run_turn(store, build(provider), f"look\n{marker_for(shot)}")

        assert provider.turns == 2
        for request in provider.requests:
            first_user = next(m for m in request["messages"] if m["role"] == "user")
            assert isinstance(first_user["content"], list), "the image was lost"


class TestImagesFromTools:
    """`browser screenshot` returns a marker so the model actually sees the page. That
    makes tool output a second source of image markers -- and tool output includes
    `read_file`, which returns file *contents*. A file containing the line
    `[image: /somewhere/else.png]` must not make ramp fetch that path and ship it to the
    endpoint on the file author's behalf."""

    def test_a_screenshot_from_ramps_own_directory_attaches(self, workspace: Path) -> None:
        shots = workspace / "shots"
        shots.mkdir()
        shot = shots / "page.png"
        shot.write_bytes(RED_PNG)

        messages, count = attach(
            [{"role": "tool", "content": f"{marker_for(shot)}\n\nHome — http://x/"}],
            trusted_roots=[shots],
        )

        assert count == 1
        assert isinstance(messages[0]["content"], list)
        assert messages[0]["content"][1]["type"] == "image_url"  # type: ignore[index]

    def test_a_marker_planted_in_a_file_is_ignored(self, workspace: Path) -> None:
        """The injection this guards: `read_file` returns whatever the file says."""
        shots = workspace / "shots"
        shots.mkdir()
        elsewhere = workspace / "secret.png"
        elsewhere.write_bytes(RED_PNG)

        messages, count = attach(
            [{"role": "tool", "content": f"# notes\n{marker_for(elsewhere)}\nend"}],
            trusted_roots=[shots],
        )

        assert count == 0
        assert messages[0]["content"] == f"# notes\n{marker_for(elsewhere)}\nend"

    def test_no_trusted_roots_means_no_tool_attachment(self, workspace: Path) -> None:
        """A session with no browser has nothing a tool may legitimately attach."""
        shot = workspace / "page.png"
        shot.write_bytes(RED_PNG)

        assert attach([{"role": "tool", "content": marker_for(shot)}])[1] == 0

    def test_a_traversal_out_of_the_trusted_root_is_refused(self, workspace: Path) -> None:
        shots = workspace / "shots"
        shots.mkdir()
        outside = workspace / "outside.png"
        outside.write_bytes(RED_PNG)

        assert attach(
            [{"role": "tool", "content": marker_for(shots / ".." / "outside.png")}],
            trusted_roots=[shots],
        )[1] == 0

    def test_a_user_message_is_not_restricted(self, workspace: Path, shot: Path) -> None:
        """The user typed the `@`. Restricting them to ramp's cache would break the
        feature entirely."""
        assert attach(user(marker_for(shot)), trusted_roots=[workspace / "shots"])[1] == 1
