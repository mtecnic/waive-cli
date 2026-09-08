"""A command that leaves a process listening on the network is said out loud.

The terminal's `start_new_session=True` makes the shell's pid the session id of every
process it spawns, so a listener is attributed to a command by that id, never by a
guess about ports or names."""

from __future__ import annotations

import os
import socket
from pathlib import Path

from ramp.terminal import TerminalSession, run_command
from ramp.tui.presentation import describe
from ramp.util.listeners import Listener, left_listening
from tests.scripted import until


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class TestLeftListening:
    def test_finds_this_process_by_its_session_id(self) -> None:
        with socket.socket() as wide, socket.socket() as narrow:
            wide.bind(("0.0.0.0", 0))
            wide.listen()
            narrow.bind(("127.0.0.1", 0))
            narrow.listen()
            wide_port, narrow_port = wide.getsockname()[1], narrow.getsockname()[1]
            found = {
                (item.port, item.address, item.wide)
                for item in left_listening({os.getsid(0)})
            }
        assert (wide_port, "0.0.0.0", True) in found
        assert (narrow_port, "127.0.0.1", False) in found

    def test_a_session_nobody_has_is_empty(self) -> None:
        assert left_listening({2**22 - 3}) == []
        assert left_listening(set()) == []

    def test_describe_says_who_can_reach_it(self) -> None:
        assert "every interface" in Listener(7, "python3", "0.0.0.0", 8080).describe()
        assert "this machine only" in Listener(7, "python3", "127.0.0.1", 8080).describe()


class TestThroughACommand:
    async def test_a_server_left_behind_is_reported_and_attributed(self, tmp_path: Path) -> None:
        port = free_port()
        result = await run_command(
            f"python3 -m http.server {port} --bind 127.0.0.1 >/dev/null 2>&1 & echo $!",
            tmp_path,
            timeout=30,
        )
        pid = int(result.stdout.split()[0])
        try:
            assert result.exit_code == 0
            assert [(item.port, item.address) for item in result.listeners] == [(port, "127.0.0.1")]
            assert result.listeners[0].pid == pid
            rendered = result.render()
            assert "left a process listening" in rendered
            assert "kill <pid>" in rendered and "background=true" in rendered
            assert "reachable from other machines" not in rendered, "loopback is not wide"

            session = TerminalSession.create(tmp_path / "logs")
            session.note(result)
            still = await session.shutdown()
            assert [item.pid for item in still] == [pid], "reported at the end, never killed"
        finally:
            os.kill(pid, 9)
        await until(lambda: left_listening({pid}) == [])
        assert await session.shutdown() == []

    async def test_a_command_that_leaves_nothing_says_nothing(self, tmp_path: Path) -> None:
        result = await run_command("echo hi", tmp_path, timeout=30)
        assert result.listeners == []
        assert "listening" not in result.render()

    def test_the_tui_line_names_it(self) -> None:
        from ramp.tool.base import ToolResult

        text = describe(
            "terminal",
            ToolResult(content="", metadata={"command": "python3 -m http.server", "exit_code": 0,
                                              "listeners": ["python3 (pid 7) on 0.0.0.0:8080, every interface"]}),
            None,
        )
        assert "left listening: python3 (pid 7) on 0.0.0.0:8080" in text
