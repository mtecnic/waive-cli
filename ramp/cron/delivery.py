"""Delivering scheduled job output (ARCH.md §12).

A cron job that runs at 3am and prints to a terminal nobody is watching has done
nothing useful. Delivery writes the result somewhere it will actually be seen.

Three sinks, all optional and all failure-tolerant: a job's output must never be lost
because a webhook was down.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from ramp.util.env import child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)


class DeliveryMode(StrEnum):
    LOG = "log"          # append to a per-job log file
    FILE = "file"        # overwrite a named file with the latest result
    COMMAND = "command"  # pipe the result into a command (notify-send, mail, curl)


@dataclass(slots=True)
class DeliveryTarget:
    mode: DeliveryMode
    destination: str = ""

    @classmethod
    def parse(cls, raw: str) -> DeliveryTarget:
        """``log``, ``file:/path``, or ``command:notify-send waive``."""
        mode, _, destination = raw.partition(":")
        try:
            return cls(mode=DeliveryMode(mode.strip()), destination=destination.strip())
        except ValueError:
            return cls(mode=DeliveryMode.LOG)


async def deliver(
    target: DeliveryTarget, job_name: str, output: str, *, ok: bool, cron_dir: Path
) -> bool:
    """Send one job's result. Returns whether it landed."""
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    status = "ok" if ok else "FAILED"
    body = f"[{stamp}] {job_name}: {status}\n{output.strip()}\n"

    try:
        if target.mode is DeliveryMode.LOG:
            path = cron_dir / "logs" / f"{_safe(job_name)}.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(body + "\n")
            return True

        if target.mode is DeliveryMode.FILE:
            if not target.destination:
                return False
            path = Path(target.destination).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
            return True

        return await _run_command(target.destination, body)

    except OSError as exc:
        log.error("could not deliver output for %s: %s", job_name, exc)
        return False


async def _run_command(command: str, body: str) -> bool:
    """Pipe the result into a command on stdin."""
    if not command.strip():
        return False

    import asyncio
    import contextlib

    try:
        process = await asyncio.create_subprocess_exec(
            "/bin/bash",
            "-c",
            command,
            env=child_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        log.error("delivery command failed to start: %s", exc)
        return False

    try:
        try:
            _, stderr = await asyncio.wait_for(
                process.communicate(body.encode()), timeout=30.0
            )
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            log.error("delivery command timed out")
            return False

        if process.returncode != 0:
            log.error("delivery command exited %s: %s", process.returncode,
                      stderr.decode("utf-8", "replace")[:200])
            return False
        return True
    finally:
        release(process)


def history(cron_dir: Path, job_name: str, limit: int = 20) -> list[str]:
    """Recent delivered results for a job, newest last."""
    path = cron_dir / "logs" / f"{_safe(job_name)}.log"
    if not path.is_file():
        return []
    try:
        blocks = path.read_text(encoding="utf-8", errors="replace").split("\n\n")
    except OSError:
        return []
    return [b for b in blocks if b.strip()][-limit:]


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in name) or "job"


def summarise(output: str, limit: int = 400) -> str:
    """A one-line-ish digest, for a notification that cannot show much."""
    text = " ".join(output.split())
    return text if len(text) <= limit else text[:limit] + "…"
