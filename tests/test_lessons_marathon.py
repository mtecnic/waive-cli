"""Regressions from one ten-hour session that finished its work the hard way.

Each of these is a defect the transcript proves, not one inferred from reading code.
Session `8170dbaae0a94976`, 366 messages, 196 tool calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.file.output_store import OutputStore, prune_directory
from ramp.session.images import MAX_ATTACHED, attach, marker_for
from ramp.terminal.foreground import run_command
from ramp.tool.builtin.todo import TodoList, TodoState, TodoTool
from ramp.util.fs import PathEscapeError, resolve_in_workspace
from tests.scripted import until

RED_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080200000090"
    "7753de0000000c4944415408d763f8cfc000000301010018dd8db00000000049454e44ae426082"
)


def _shot(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(RED_PNG)
    return path


def _images(message: object) -> int:
    content = message["content"]  # type: ignore[index]
    if not isinstance(content, list):
        return 0
    return sum(1 for part in content if part["type"] == "image_url")


class TestThreeScreenshotsCannotKillATurn:
    """At 15:23 the endpoint answered `Failed to apply Qwen3VLProcessor` on a payload of
    three 1280x720 images, and the 64k fallback overflowed on the same history. Three
    screenshot markers were live at once -- all inside a single turn -- because every
    marker in history re-attached on every request, forever."""

    def test_only_the_newest_two_are_sent(self, tmp_path: Path) -> None:
        shots = [_shot(tmp_path, f"page-{n}.png") for n in range(3)]
        rendered = [
            {"role": "user", "content": "check the page"},
            *[
                {"role": "tool", "content": f"{marker_for(shot)}\n\nsnapshot"}
                for shot in shots
            ],
        ]

        messages, count = attach(rendered, trusted_roots=[tmp_path])

        assert count == MAX_ATTACHED == 2
        assert sum(_images(m) for m in messages) == 2
        assert _images(messages[1]) == 0, "the oldest of the three is the one dropped"

    def test_a_dropped_marker_says_so(self, tmp_path: Path) -> None:
        """Silence would leave the model describing a picture it never received."""
        shots = [_shot(tmp_path, f"page-{n}.png") for n in range(3)]
        rendered = [
            {"role": "user", "content": "look"},
            *[{"role": "tool", "content": marker_for(shot)} for shot in shots],
        ]

        messages, _ = attach(rendered, trusted_roots=[tmp_path])

        assert "not attached" in messages[1]["content"]

    def test_an_earlier_turn_ships_nothing(self, tmp_path: Path) -> None:
        old, new = _shot(tmp_path, "old.png"), _shot(tmp_path, "new.png")
        rendered = [
            {"role": "user", "content": "first question"},
            {"role": "tool", "content": marker_for(old)},
            {"role": "assistant", "content": "answered"},
            {"role": "user", "content": "second question"},
            {"role": "tool", "content": marker_for(new)},
        ]

        messages, count = attach(rendered, trusted_roots=[tmp_path])

        assert count == 1
        assert _images(messages[1]) == 0
        assert "not attached" in messages[1]["content"]
        assert _images(messages[4]) == 1

    def test_a_dropped_marker_reads_the_same_from_either_side_of_the_boundary(
        self, tmp_path: Path
    ) -> None:
        """The text of an old message must not change as later turns arrive.

        It used to: the reason was "superseded by a newer one" while the marker was
        still inside the current turn and "from an earlier turn" once a new user
        message pushed the boundary past it. That rewrites a message near the front of
        the request, which is the one place a provider's cached prefix cannot absorb.
        """
        dropped = _shot(tmp_path, "dropped.png")
        newer = [_shot(tmp_path, f"newer-{n}.png") for n in range(2)]
        # Dropped because two newer markers in the same turn crowd it out.
        superseded = [
            {"role": "user", "content": "look"},
            {"role": "tool", "content": marker_for(dropped)},
            *[{"role": "tool", "content": marker_for(shot)} for shot in newer],
        ]
        # Dropped because the turn boundary has moved past it.
        earlier = [
            {"role": "user", "content": "look"},
            {"role": "tool", "content": marker_for(dropped)},
            {"role": "assistant", "content": "answered"},
            {"role": "user", "content": "again"},
            *[{"role": "tool", "content": marker_for(shot)} for shot in newer],
        ]

        first, _ = attach(superseded, trusted_roots=[tmp_path])
        second, _ = attach(earlier, trusted_roots=[tmp_path])

        assert _images(first[1]) == 0 and _images(second[1]) == 0
        assert first[1]["content"] == second[1]["content"]

    def test_the_same_file_twice_is_one_image(self, tmp_path: Path) -> None:
        """Two of the three that broke the endpoint were the same file -- the old
        screenshot name was a hash of the URL, so every capture overwrote the last."""
        shot = _shot(tmp_path, "page.png")
        rendered = [
            {"role": "user", "content": "look"},
            {"role": "tool", "content": marker_for(shot)},
            {"role": "tool", "content": marker_for(shot)},
        ]

        _, count = attach(rendered, trusted_roots=[tmp_path])

        assert count == 1


class TestScreenshotNames:
    def test_two_captures_of_one_page_are_two_files(self, tmp_path: Path) -> None:
        """One URL used to mean one filename, overwritten in place -- so every earlier
        marker in history silently resolved to the newest picture."""
        from ramp.browser.session import BrowserSession

        session = BrowserSession(screenshot_dir=tmp_path)
        url = "http://localhost:5173/"

        assert session.next_shot_path(url) != session.next_shot_path(url)

    def test_two_processes_do_not_collide(self, tmp_path: Path) -> None:
        """`hash()` of a str is salted per process, so the old name was not stable across
        runs either: two ramps sharing a cache directory clobbered each other."""
        from ramp.browser.session import BrowserSession

        one = BrowserSession(screenshot_dir=tmp_path).next_shot_path("http://x/")
        two = BrowserSession(screenshot_dir=tmp_path).next_shot_path("http://x/")

        assert one != two

    def test_the_name_says_which_page_it_is(self, tmp_path: Path) -> None:
        from ramp.browser.session import BrowserSession

        path = BrowserSession(screenshot_dir=tmp_path).next_shot_path("http://localhost:5173/")

        assert path.name.startswith("localhost-5173-")
        assert path.suffix == ".png"

    async def test_the_real_capture_writes_there(self, tmp_path: Path) -> None:
        from ramp.browser import session as module
        from ramp.browser.session import BrowserSession

        session = BrowserSession(screenshot_dir=tmp_path)
        tmp_path.mkdir(parents=True, exist_ok=True)
        path = session.next_shot_path("http://localhost:5173/")
        await module._capture(_FakePage("http://localhost:5173/"), path, False)

        assert path.read_bytes() == RED_PNG


class _FakePage:
    def __init__(self, url: str) -> None:
        self.url = url

    async def screenshot(self, path: str, full_page: bool = False) -> None:
        Path(path).write_bytes(RED_PNG)


class TestSpilledOutputCanBeRead:
    """`OutputStore.spill` tells the model to read the file back with `read_file`, and
    the workspace guard refused that exact path. 153 spill files existed; it failed
    twice in the first minutes of the session."""

    def test_the_path_it_hands_out_resolves(self, tmp_path: Path) -> None:
        store = OutputStore(tmp_path / "cache" / "output")
        advice = store.spill("x" * 50_000, tool="terminal")
        path = advice.split("saved to ")[1].split("\n")[0].strip()

        resolved = resolve_in_workspace(
            path, tmp_path / "work", allow_outside=False, extra_roots=(store.directory,)
        )

        assert resolved.read_text().startswith("x")

    def test_writing_there_is_still_refused(self, tmp_path: Path) -> None:
        """Read access only. Nothing needs to write into ramp's cache."""
        store = OutputStore(tmp_path / "cache" / "output")

        with pytest.raises(PathEscapeError):
            resolve_in_workspace(
                store.directory / "x.txt", tmp_path / "work", allow_outside=False
            )

    def test_an_unrelated_path_is_still_refused(self, tmp_path: Path) -> None:
        store = OutputStore(tmp_path / "cache" / "output")

        with pytest.raises(PathEscapeError):
            resolve_in_workspace(
                "/etc/passwd",
                tmp_path / "work",
                allow_outside=False,
                extra_roots=(store.directory,),
            )

    def test_old_files_are_pruned(self, tmp_path: Path) -> None:
        import os
        import time

        shot = _shot(tmp_path, "old.png")
        os.utime(shot, (time.time() - 8 * 86400,) * 2)
        fresh = _shot(tmp_path, "new.png")

        assert prune_directory(tmp_path, "*.png") == 1
        assert fresh.exists() and not shot.exists()


class TestTheTerminal:
    async def test_a_killed_command_keeps_what_it_printed(self, tmp_path: Path) -> None:
        """`nohup npx vite … & sleep 3; tail -5` did its real work in three seconds and
        reported `[no output]`, because the captured bytes lived in a coroutine the
        timeout cancelled."""
        result = await run_command(
            "echo 'server ready on 5173'; sleep 30", tmp_path, timeout=1.5
        )

        assert result.timed_out
        assert "server ready on 5173" in result.render()

    async def test_an_ampersand_command_just_works_now(self, tmp_path: Path) -> None:
        """The `&` refusal is gone, on the strength of two kinds of evidence: the hang
        it guarded against was fixed at the root (`_read_until_exit` returns the moment
        the shell exits), and a live session then paid two failed round trips to the
        refusal for commands that would simply have worked. The original
        repro now completes in the time its real work takes."""
        log = tmp_path / "v.log"
        result = await run_command(
            f"nohup bash -c 'echo ready; sleep 30' > {log} 2>&1 & echo $!; sleep 0.2; cat {log}",
            tmp_path,
            timeout=30,
        )
        try:
            assert not result.timed_out
            assert result.exit_code == 0
            assert "ready" in result.stdout
            assert result.duration_ms < 10_000
        finally:
            import contextlib as _ctx
            import os as _os
            import signal as _signal

            with _ctx.suppress(ProcessLookupError, ValueError):
                _os.kill(int(result.stdout.split()[0]), _signal.SIGKILL)


class TestTickingItemsOff:
    """Three `todo` calls in 366 messages. Marking one item done meant re-emitting all
    seven task strings verbatim, from a context where the list had been compacted away."""

    async def test_one_item_completes_without_resending_the_list(self, tmp_path: Path) -> None:
        todos = TodoList(items=[("a", TodoState.PENDING), ("b", TodoState.PENDING)])
        context = _context(tmp_path, todos)

        result = await TodoTool().run(
            TodoTool.input_model(action="complete", completed=[1], in_progress=2), context
        )

        assert [state for _, state in todos.items] == [
            TodoState.COMPLETED,
            TodoState.IN_PROGRESS,
        ]
        assert [text for text, _ in todos.items] == ["a", "b"], "the text is untouched"
        assert "1/2 complete" in result.content

    async def test_a_number_that_is_not_there_is_refused(self, tmp_path: Path) -> None:
        todos = TodoList(items=[("a", TodoState.PENDING)])

        from ramp.error.types import ToolError

        with pytest.raises(ToolError, match="no task numbered 4"):
            await TodoTool().run(
                TodoTool.input_model(action="complete", completed=[4]),
                _context(tmp_path, todos),
            )

    async def test_dropping_unfinished_work_is_reported(self, tmp_path: Path) -> None:
        """A seven-item milestone list vanished mid-session with nothing to show it had
        ever existed."""
        todos = TodoList(
            items=[("done thing", TodoState.COMPLETED), ("M1 land data", TodoState.PENDING)]
        )

        result = await TodoTool().run(
            TodoTool.input_model(action="set", tasks=["something else"]),
            _context(tmp_path, todos),
        )

        assert "Dropped 1 unfinished task(s)" in result.content
        assert "M1 land data" in result.content

    async def test_a_clean_replacement_says_nothing(self, tmp_path: Path) -> None:
        todos = TodoList(items=[("done thing", TodoState.COMPLETED)])

        result = await TodoTool().run(
            TodoTool.input_model(action="set", tasks=["next"]), _context(tmp_path, todos)
        )

        assert "Dropped" not in result.content


def _context(workdir: Path, todos: TodoList) -> object:
    from ramp.config.schema import PermissionConfig
    from ramp.permission.manager import PermissionManager
    from ramp.tool.base import ToolContext

    return ToolContext(
        session_id="s1",
        workdir=workdir,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        todos=todos,
    )


class TestTheSummaryIsNotSomethingYouSaid:
    """Compaction writes its summary with role='user' -- deliberately, because a second
    system message mid-conversation confuses local models. The consequence was a row in
    every transcript, search index and archive that nobody had typed."""

    async def test_the_flag_survives_a_round_trip(self, tmp_path: Path) -> None:
        from ramp.agent.compaction import summary_message
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await store.create_session(session_id="s1")
            await store.add_message("s1", summary_message("earlier: we built a thing"))

            (stored,) = await store.get_messages("s1")
            assert stored.synthetic
            assert stored.role.value == "user", "the wire role is unchanged"
        finally:
            await store.close()

    async def test_a_real_prompt_is_not_flagged(self, tmp_path: Path) -> None:
        from ramp.session.message import Message, Role
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await store.create_session(session_id="s1")
            await store.add_message("s1", Message(role=Role.USER, content="do the thing"))

            (stored,) = await store.get_messages("s1")
            assert not stored.synthetic
        finally:
            await store.close()

    async def test_it_does_not_come_back_from_search(self, tmp_path: Path) -> None:
        """The messages it summarises are hidden from the model, not deleted -- they are
        still indexed, so the summary would be a duplicate hit."""
        from ramp.agent.compaction import summary_message
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            await store.create_session(session_id="s1")
            await store.add_message("s1", summary_message("we discussed kittens"))

            assert await store.search("kittens") == []
        finally:
            await store.close()

    async def test_the_table_lands_on_an_existing_database(self, tmp_path: Path) -> None:
        """A new *column* would have worked on a fresh database and silently done nothing
        on the only one that matters."""
        from ramp.session.store import SessionStore

        path = tmp_path / "s.db"
        store = SessionStore(path)
        await store.open()
        await store.db.execute("DROP TABLE message_flags")
        await store.db.commit()
        await store.close()

        store = SessionStore(path)
        await store.open()
        try:
            async with store.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='message_flags'"
            ) as cursor:
                assert await cursor.fetchone() is not None
        finally:
            await store.close()

    def test_the_archive_carries_it(self) -> None:
        from ramp.agent.compaction import summary_message
        from ramp.session.message import Message

        original = summary_message("something")
        assert Message.from_archive(original.to_archive()).synthetic


class TestTheModelKnowsWhereItIs:
    """Asked "which vllm are we hitting?", the agent answered "no vLLM at all -- I run
    locally; there is no LLM endpoint involved in this session"."""

    async def test_the_prompt_names_the_model_and_the_endpoint(self, tmp_path: Path) -> None:
        from ramp.context.builder import ContextBuilder

        builder = ContextBuilder(workdir=tmp_path)
        builder.served_model = "lan/Qwen3.8-27B-NVFP4"
        builder.served_endpoint = "http://192.0.2.24:8000"

        prompt = await builder.build()

        assert "lan/Qwen3.8-27B-NVFP4" in prompt
        assert "http://192.0.2.24:8000" in prompt

    async def test_it_says_nothing_when_nothing_resolved(self, tmp_path: Path) -> None:
        from ramp.context.builder import ContextBuilder

        prompt = await ContextBuilder(workdir=tmp_path).build()

        assert "You are being served as" not in prompt


class TestTheArchiveSeesAnOpenSession:
    """157 of 198 sessions were archived. The ten-hour one was not: sync ran at session
    start and at clean shutdown, and nothing in between. `archive.interval_seconds` was
    declared, documented in `waive config`, and read by nothing at all."""

    async def test_the_setting_is_now_wired(self, workspace: Path, isolated_home: Path) -> None:
        import asyncio

        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            runtime.config.archive.interval_seconds = 1
            flushes = 0

            async def counted(**kwargs: object) -> None:
                nonlocal flushes
                flushes += 1

            runtime.archive_now = counted  # type: ignore[assignment,method-assign]
            task = asyncio.create_task(runtime._archive_in_background())
            # Waits for the third flush rather than for 2.4 seconds. The duration was
            # sized for an idle machine; under load the interval slips and the test
            # reports a bug that is not there.
            try:
                await until(lambda: flushes >= 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            assert flushes >= 3, "one at start, then one per interval"
        finally:
            await runtime.aclose()

    async def test_zero_keeps_the_old_behaviour(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        import asyncio

        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            runtime.config.archive.interval_seconds = 0
            flushes = 0

            async def counted(**kwargs: object) -> None:
                nonlocal flushes
                flushes += 1

            runtime.archive_now = counted  # type: ignore[assignment,method-assign]
            await asyncio.wait_for(runtime._archive_in_background(), timeout=2)

            assert flushes == 1, "the opening flush only, and then it returns"
        finally:
            await runtime.aclose()
