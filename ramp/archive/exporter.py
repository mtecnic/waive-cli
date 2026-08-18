"""Getting conversations out of SQLite and into the archive.

The ordering rule that matters: **append first, record the cursor second.** The other
way round loses messages permanently and silently -- the cursor says exported, the file
disagrees, and nothing ever reads it again to find out.

Everything here is best-effort by design. An archive that raised into the agent loop
would turn a backup feature into a way to lose a session, so `sync()` catches at every
stage and reports what it managed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ramp.archive import format as fmt
from ramp.archive.redact import Finding, scan_records, write_report
from ramp.archive.repo import ArchiveRepo
from ramp.config.schema import ArchiveConfig
from ramp.session.store import Session, SessionStore
from ramp.util.git import GitError
from ramp.util.log import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class ArchiveResult:
    """What one sync managed. Never an exception."""

    sessions: int = 0
    messages: int = 0
    commit: str = ""
    pushed: bool = False
    error: str = ""
    push_error: str = ""
    created_repo: bool = False
    findings: list[Finding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error

    def describe(self) -> str:
        if self.error:
            return f"archive failed: {self.error}"
        if not self.sessions:
            return "archive is up to date"
        parts = [f"{self.sessions} session{'' if self.sessions == 1 else 's'}"]
        parts.append(f"{self.messages} message{'' if self.messages == 1 else 's'}")
        if self.commit:
            parts.append(f"commit {self.commit}")
        if self.pushed:
            parts.append("pushed")
        elif self.push_error:
            parts.append("push failed")
        return " · ".join(parts)


class Archiver:
    """Exports pending sessions, commits them, and optionally pushes."""

    def __init__(
        self,
        store: SessionStore,
        config: ArchiveConfig,
        profile: str,
        report_path: Path,
    ) -> None:
        self.store = store
        self.config = config
        self.profile = profile
        self.report_path = report_path
        self.repo = ArchiveRepo(config)

    async def sync(
        self, *, session_ids: Sequence[str] | None = None, push: bool | None = None
    ) -> ArchiveResult:
        """Export everything pending, commit, optionally push. Never raises."""
        result = ArchiveResult()
        try:
            result.created_repo = await self.repo.ensure()
        except (GitError, OSError) as exc:
            result.error = str(exc)
            return result

        try:
            pending = await self._pending(session_ids)
            for session in pending:
                exported = await self._export(session, result)
                if exported:
                    result.sessions += 1
                    result.messages += exported

            if not result.sessions:
                return result

            self._write_manifest()
            if self.config.scan_secrets and result.findings:
                write_report(self.report_path, result.findings)
                log.warning(
                    "archive: %d credential-shaped string(s) committed", len(result.findings)
                )

            result.commit = await self.repo.commit(*self._message(pending, result))
        except (GitError, OSError) as exc:
            result.error = str(exc)
            return result

        wants_push = self.config.push if push is None else push
        if wants_push and self.config.remote and result.commit:
            try:
                await self.repo.push()
                result.pushed = True
            except GitError as exc:
                # Never fatal. The commit is local, and the next sync retries it.
                result.push_error = str(exc)
                log.warning("archive push failed: %s", exc)

        return result

    # --- internals -------------------------------------------------------------------

    async def _pending(self, session_ids: Sequence[str] | None) -> list[Session]:
        sessions = await self.store.sessions_pending_archive(profile=self.profile)
        if session_ids is not None:
            wanted = set(session_ids)
            sessions = [s for s in sessions if s.id in wanted]
        if self.config.detail == "simple":
            # A subagent transcript is ramp talking to itself. Dense tool-use traces,
            # which is why `advanced` keeps them -- but not a conversation anyone had.
            sessions = [s for s in sessions if fmt.session_kind(s) != "subagent"]
        return sessions

    async def _export(self, session: Session, result: ArchiveResult) -> int:
        path = fmt.session_path(self.repo.root, session)
        cursor = await self.store.archive_cursor(session.id)
        if cursor == 0:
            # No local record, but the file may exist -- a fresh clone of the archive,
            # or a database that was reset. Reading it back is what stops a duplicate.
            cursor = fmt.last_archived_id(path)

        messages = await self.store.messages_after(session.id, cursor)
        if self.config.detail == "simple":
            messages = [m for m in messages if not m.hidden]
        if not messages:
            return 0

        lines: list[str] = []
        if not path.exists():
            lines.append(fmt.encode_header(session))
        records = [m.to_archive(detail=self.config.detail) for m in messages]
        lines.extend(fmt.encode_message(m, self.config.detail) for m in messages)

        if self.config.scan_secrets:
            result.findings.extend(scan_records(session.id, records))

        # Append, *then* record. Never the other way round.
        fmt.append(path, lines)
        highest = max(m.id or 0 for m in messages)
        await self.store.set_archive_cursor(
            session.id, highest, str(path.relative_to(self.repo.root))
        )
        return len(messages)

    def _write_manifest(self) -> None:
        entries: dict[str, fmt.ManifestEntry] = {
            e.session_id: e for e in fmt.read_manifest(self.repo.root)
        }
        for path in (self.repo.root / "sessions").rglob("*.jsonl"):
            entry = self._describe(path)
            if entry is not None:
                entries[entry.session_id] = entry
        fmt.write_manifest(self.repo.root, list(entries.values()))

    def _describe(self, path: Path) -> fmt.ManifestEntry | None:
        import json

        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        if not lines:
            return None
        try:
            header = json.loads(lines[0])
        except json.JSONDecodeError:
            return None
        if header.get("type") != "session":
            return None

        return fmt.ManifestEntry(
            session_id=str(header.get("id", "")),
            path=str(path.relative_to(self.repo.root)),
            profile=str(header.get("profile") or "default"),
            kind=str(header.get("kind") or "session"),
            title=str(header.get("title") or ""),
            workdir=str(header.get("workdir") or ""),
            messages=sum(1 for line in lines[1:] if line.strip()),
            updated_at=str(header.get("updated_at") or ""),
        )

    def _message(self, sessions: list[Session], result: ArchiveResult) -> tuple[str, str]:
        subject = (
            f"archive: {result.sessions} session{'' if result.sessions == 1 else 's'}, "
            f"{result.messages} message{'' if result.messages == 1 else 's'}"
        )
        body_lines = [f"profile: {self.profile}"]
        for session in sessions[:20]:
            title = (session.title or fmt.session_kind(session)).replace("\n", " ")[:60]
            body_lines.append(f"{session.id[:8]}  {title}")
        if len(sessions) > 20:
            body_lines.append(f"… and {len(sessions) - 20} more")
        return subject, "\n".join(body_lines)
