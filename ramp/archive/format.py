"""What an archived conversation looks like on disk.

JSONL, one file per session, **append-only**. Append-only is the whole design: a sync
that rewrote each file would rewrite its git blob every time, and a repo of a few
hundred conversations would grow superlinearly for no benefit.

    <archive>/
      README.md
      manifest.json
      sessions/<profile>/<YYYY>/<MM>/<session-id>.jsonl

Partitioned by date rather than by project. A working directory is unbounded in length,
is not a safe filename, leaks directory structure into the repo, and changes the moment
a project moves. It is a *field* on the header record instead -- which is what anything
reading this later would group on anyway.

Line 1 of each file is the session header; every line after it is a message. Both carry
a version, so a reader can tell which shape it is holding.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from ramp.session.message import ARCHIVE_VERSION, Message
from ramp.session.store import Session, session_to_archive
from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)

README = """\
# waive archive

Conversations exported by [Waive](https://github.com/mtecnic/waive-cli), one JSONL file per
session under `sessions/<profile>/<year>/<month>/`.

The first line of each file describes the session; every line after it is one message.

**This is not encrypted, and it is not filtered.** It contains whatever the agent saw --
files that were read, terminal output, anything pasted into a prompt. Keep the remote
private.
"""

GITIGNORE = "*.tmp\n.ramp-archive.lock\n"


def session_path(root: Path, session: Session) -> Path:
    """Where a session's file lives. Stable for the life of the session."""
    when = session.created_at
    return (
        root
        / "sessions"
        / (session.profile or "default")
        / f"{when:%Y}"
        / f"{when:%m}"
        / f"{session.id}.jsonl"
    )


def session_kind(session: Session) -> str:
    """`subagent` for a transcript ramp generated for itself, else `session`."""
    return "subagent" if (session.title or "") == "subagent" else "session"


def encode_header(session: Session) -> str:
    return json.dumps(session_to_archive(session, session_kind(session)), ensure_ascii=False)


def encode_message(message: Message, detail: str) -> str:
    return json.dumps(message.to_archive(detail=detail), ensure_ascii=False)


def append(path: Path, lines: list[str]) -> None:
    """Add lines to a session file, creating it if needed.

    Not atomic, deliberately: an atomic write means rewriting the whole file. A torn
    append leaves a truncated last line, which ``last_archived_id`` detects and the next
    sync re-appends from the recorded cursor.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("".join(f"{line}\n" for line in lines))


def last_archived_id(path: Path) -> int:
    """The highest message id already in a file, or 0.

    The fallback cursor. ``archive_state`` is local to one machine but the repo is
    portable, so on a fresh clone the table is empty and a naive exporter would append
    everything a second time. Reading the file back is what makes that impossible.
    """
    if not path.is_file():
        return 0
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        log.warning("could not read %s: %s", path, exc)
        return 0

    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn final append; the line before it is still good
        if record.get("type") == "message" and isinstance(record.get("id"), int):
            return int(record["id"])
    return 0


@dataclass(slots=True)
class ManifestEntry:
    session_id: str
    path: str
    profile: str
    kind: str
    title: str = ""
    workdir: str = ""
    messages: int = 0
    updated_at: str = ""


def write_manifest(root: Path, entries: list[ManifestEntry]) -> None:
    """An index of the archive, regenerated each sync.

    Written atomically -- unlike the session files, this one is rewritten wholesale, and
    a half-written index is worse than a stale one.
    """
    payload = {
        "v": ARCHIVE_VERSION,
        "sessions": [asdict(e) for e in sorted(entries, key=lambda e: e.session_id)],
    }
    atomic_write_bytes(
        root / "manifest.json",
        (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    )


def read_manifest(root: Path) -> list[ManifestEntry]:
    path = root / "manifest.json"
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("could not read the archive manifest: %s", exc)
        return []
    return [ManifestEntry(**e) for e in payload.get("sessions", []) if isinstance(e, dict)]
