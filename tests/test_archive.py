"""Mirroring conversations into a git repo.

Two failures here are the ones that would actually hurt, and neither announces itself:
**losing messages** because the cursor moved before the write landed, and **leaking a
credential** because nothing looked. Most of what follows is about those two.

The rest is about a repo staying usable: appends that do not duplicate on a second run,
a cursor that can be rebuilt from the files when the database is gone, and a push failure
that stays a warning instead of taking the session down with it.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ramp.archive import format as fmt
from ramp.archive.exporter import Archiver
from ramp.archive.redact import RULES, Finding, mask, scan, scan_records
from ramp.archive.repo import ArchiveRepo, mask_remote
from ramp.config.schema import ArchiveConfig
from ramp.session.message import Message, Role, ToolCallRecord
from ramp.session.store import SessionStore


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
async def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    s = SessionStore(tmp_path / "sessions.db")
    await s.open()
    yield s
    await s.close()


@pytest.fixture
def config(tmp_path: Path) -> ArchiveConfig:
    return ArchiveConfig(enabled=True, path=tmp_path / "archive", detail="advanced")


@pytest.fixture
def archiver(store: SessionStore, config: ArchiveConfig, tmp_path: Path) -> Archiver:
    return Archiver(store, config, "default", tmp_path / "report.json")


async def seed(store: SessionStore, session_id: str, *texts: str, title: str = "") -> str:
    session = await store.create_session(
        session_id=session_id, workdir="/w", profile="default", title=title or None
    )
    for text in texts:
        await store.add_message(session.id, Message(role=Role.USER, content=text))
    return session.id


class TestLosslessness:
    """The whole "usable later" claim rests on this one assertion."""

    def test_a_full_message_round_trips(self) -> None:
        original = Message(
            role=Role.ASSISTANT,
            content="Fixed the off-by-one.",
            id=42,
            session_id="s1",
            reasoning="the slice drops the last element",
            tool_calls=[ToolCallRecord(id="c1", name="patch", arguments='{"path":"a.py"}')],
            tool_call_id=None,
            is_error=False,
            model="lan/qwen",
            tokens=1841,
            created_at=datetime(2026, 8, 18, 12, 0, tzinfo=UTC),
            hidden=True,
        )

        assert Message.from_archive(original.to_archive()) == original

    def test_a_bare_message_round_trips(self) -> None:
        original = Message(role=Role.USER, content="hello")
        assert Message.from_archive(original.to_archive()) == original

    def test_to_openai_is_not_good_enough_for_this(self) -> None:
        """Documenting why to_archive exists at all: the wire format is lossy by design."""
        message = Message(role=Role.ASSISTANT, content="x", reasoning="why", tokens=10)

        assert "reasoning" not in message.to_openai()
        assert message.to_archive()["reasoning"] == "why"


class TestSimpleAndAdvanced:
    def test_simple_keeps_the_conversation(self) -> None:
        message = Message(role=Role.USER, content="hello", reasoning="secret thoughts")
        record = message.to_archive(detail="simple")

        assert record["content"] == "hello"
        assert "reasoning" not in record
        assert "tool_calls" not in record

    def test_advanced_keeps_everything(self) -> None:
        message = Message(role=Role.USER, content="hello", reasoning="secret thoughts")
        record = message.to_archive(detail="advanced")

        assert record["reasoning"] == "secret thoughts"

    async def test_simple_leaves_subagent_transcripts_out(
        self, store: SessionStore, config: ArchiveConfig, tmp_path: Path
    ) -> None:
        """ramp talking to itself is not a conversation anyone had."""
        await seed(store, "real0001", "a real question")
        await seed(store, "sub00001", "delegated work", title="subagent")

        config.detail = "simple"
        result = await Archiver(store, config, "default", tmp_path / "r.json").sync()

        assert result.sessions == 1
        written = {p.stem for p in Path(config.path).rglob("*.jsonl")}
        assert written == {"real0001"}

    async def test_advanced_keeps_subagent_transcripts(
        self, archiver: Archiver, store: SessionStore
    ) -> None:
        await seed(store, "real0001", "a real question")
        await seed(store, "sub00001", "delegated work", title="subagent")

        result = await archiver.sync()

        assert result.sessions == 2

    async def test_the_header_says_which_kind_it_is(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        await seed(store, "sub00001", "delegated work", title="subagent")
        await archiver.sync()

        path = next(Path(config.path).rglob("sub00001.jsonl"))
        header = json.loads(path.read_text().splitlines()[0])

        assert header["kind"] == "subagent"
        assert header["workdir"] == "/w"


class TestIncrementalExport:
    async def test_a_second_sync_with_no_changes_does_nothing(
        self, archiver: Archiver, store: SessionStore
    ) -> None:
        await seed(store, "aaa00001", "one")
        assert (await archiver.sync()).sessions == 1

        again = await archiver.sync()

        assert again.sessions == 0
        assert again.commit == ""

    async def test_new_messages_are_appended_not_duplicated(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        session = await seed(store, "aaa00001", "one", "two")
        await archiver.sync()
        await store.add_message(session, Message(role=Role.USER, content="three"))

        result = await archiver.sync()
        path = next(Path(config.path).rglob("aaa00001.jsonl"))
        lines = path.read_text().splitlines()

        assert result.messages == 1
        assert len(lines) == 4, "header + three messages"
        assert sum(1 for line in lines if '"one"' in line) == 1

    async def test_the_cursor_can_be_rebuilt_from_the_files(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        """A fresh clone of the archive has no local state. Without the fallback, the
        next sync appends every message a second time."""
        await seed(store, "aaa00001", "one", "two")
        await archiver.sync()
        await store.db.execute("DELETE FROM archive_state")
        await store.db.commit()

        result = await archiver.sync()
        lines = next(Path(config.path).rglob("aaa00001.jsonl")).read_text().splitlines()

        assert result.messages == 0
        assert len(lines) == 3

    async def test_a_torn_last_line_recovers(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        """Appends are not atomic; a crash mid-write leaves half a line."""
        session = await seed(store, "aaa00001", "one", "two")
        await archiver.sync()
        path = next(Path(config.path).rglob("aaa00001.jsonl"))
        path.write_text(path.read_text() + '{"type":"message","id":99,"cont')

        await store.add_message(session, Message(role=Role.USER, content="three"))
        result = await archiver.sync()

        assert result.messages == 1
        assert '"three"' in path.read_text()


class TestTheCursorOrdering:
    async def test_a_failed_write_does_not_advance_the_cursor(
        self, archiver: Archiver, store: SessionStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The one that loses data silently: cursor first, write second, and the
        messages are gone with nothing reporting it."""
        session = await seed(store, "aaa00001", "one")

        def explode(path: Path, lines: list[str]) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(fmt, "append", explode)
        result = await archiver.sync()

        assert result.error
        assert await store.archive_cursor(session) == 0, "the cursor moved anyway"


class TestTheRepo:
    async def test_it_creates_a_repo_and_commits(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        await seed(store, "aaa00001", "one")

        result = await archiver.sync()

        assert result.created_repo
        assert result.commit
        assert "archive: 1 session, 1 message" in git(Path(config.path), "log", "--oneline")

    async def test_the_commit_body_names_the_sessions(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        await seed(store, "aaa00001", "one", title="fixing the parser")
        await archiver.sync()

        assert "fixing the parser" in git(Path(config.path), "log", "-1", "--format=%b")

    async def test_it_does_not_need_a_global_git_identity(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        """Identity is passed per invocation, so the archive neither depends on nor
        changes the user's git setup."""
        await seed(store, "aaa00001", "one")
        await archiver.sync()

        assert "ramp" in git(Path(config.path), "log", "-1", "--format=%an")

    async def test_a_title_that_looks_like_a_shell_command_is_harmless(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        """Titles are model-generated. They reach git as argv, never through a shell."""
        await seed(store, "aaa00001", "one", title="$(touch /tmp/ramp-pwned) `id`")
        await archiver.sync()

        assert not Path("/tmp/ramp-pwned").exists()

    async def test_a_push_failure_is_reported_not_raised(
        self, store: SessionStore, config: ArchiveConfig, tmp_path: Path
    ) -> None:
        """A backup feature must never be a way to lose a session."""
        await seed(store, "aaa00001", "one")
        config.remote = str(tmp_path / "nowhere.git")
        config.push = True

        result = await Archiver(store, config, "default", tmp_path / "r.json").sync()

        assert result.commit, "the commit must survive the failed push"
        assert result.push_error
        assert not result.pushed

    async def test_a_local_remote_actually_receives_the_push(
        self, store: SessionStore, config: ArchiveConfig, tmp_path: Path
    ) -> None:
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True,
                       capture_output=True)
        await seed(store, "aaa00001", "one")
        config.remote = str(remote)
        config.push = True

        result = await Archiver(store, config, "default", tmp_path / "r.json").sync()

        assert result.pushed, result.push_error
        assert "archive:" in git(remote, "log", "--oneline")

    def test_a_remote_with_a_password_in_it_is_masked(self) -> None:
        masked = mask_remote("https://user:hunter2@github.com/x/y.git")

        assert "hunter2" not in masked
        assert "github.com/x/y.git" in masked

    async def test_ensure_is_idempotent(self, config: ArchiveConfig) -> None:
        repo = ArchiveRepo(config)

        assert await repo.ensure() is True
        assert await repo.ensure() is False


class TestTheManifest:
    async def test_it_indexes_what_was_written(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig
    ) -> None:
        await seed(store, "aaa00001", "one", "two", title="a chat")
        await archiver.sync()

        entries = fmt.read_manifest(Path(config.path))

        assert len(entries) == 1
        assert entries[0].session_id == "aaa00001"
        assert entries[0].messages == 2
        assert entries[0].title == "a chat"


class TestSecretScanning:
    @pytest.mark.parametrize(
        ("rule", "sample"),
        [
            ("openai_key", "key sk-proj-abcdefghijklmnopqrstuvwxyz012345"),
            ("github_token", "ghp_abcdefghijklmnopqrstuvwxyz1234"),
            ("aws_access_key", "AKIAIOSFODNN7EXAMPLE"),
            ("google_key", "AIzaSyD0123456789abcdefghijklmnopqrstuv"),
            ("slack_token", "xoxb-1234567890-abcdefghij"),
            ("private_key", "-----BEGIN RSA PRIVATE KEY-----"),
            ("jwt", "eyJhbGciOiJIUzI1NiIs.eyJzdWIiOiIxMjM0NTY3.SflKxwRJSMeKKF2QT4"),
            ("url_credentials", "https://user:hunter2pass@example.com/x"),
            ("assignment", 'API_KEY = "aVeryLongSecretValue1234"'),
        ],
    )
    def test_each_rule_fires(self, rule: str, sample: str) -> None:
        assert rule in {name for name, _ in scan(sample)}

    @pytest.mark.parametrize(
        "code",
        [
            "    ) -> Tuple[bool, str]:\n        token = self._session_token_value",
            "secret = config.provider.api_key_field",
            "password = form.cleaned_data.get_value",
        ],
    )
    def test_an_assignment_in_source_code_is_not_a_secret(self, code: str) -> None:
        """Found on the first real run: `token = ` inside a Python file matched, and a
        scanner that fires on ordinary source gets ignored within a day. The value now
        has to be quoted or contain a character no identifier has."""
        assert scan(code) == []

    @pytest.mark.parametrize(
        "text",
        [
            'API_KEY = "aVeryLongSecretValue1234"',
            "password: \"correct-horse-battery-staple\"",
            "API_KEY=sk-abcdefghijklmnopqrstuvwxyz",
        ],
    )
    def test_a_real_assignment_still_fires(self, text: str) -> None:
        assert "assignment" in {name for name, _ in scan(text)}

    def test_ordinary_code_is_not_flagged(self) -> None:
        """A scanner that cries wolf gets ignored inside a day."""
        code = "def parse(path):\n    return json.loads(open(path).read())\n"

        assert scan(code) == []

    def test_every_rule_is_exercised_by_a_test(self) -> None:
        """A pattern nobody sampled is a pattern that quietly stopped matching."""
        cases = TestSecretScanning.test_each_rule_fires.pytestmark[0].args[1]
        assert {rule for rule, _ in cases} == set(RULES)

    def test_a_finding_never_carries_the_secret(self) -> None:
        """The warning is printed into the TUI, which makes it a message, which the next
        sync archives -- an unmasked warning would archive the thing it found."""
        secret = "sk-proj-abcdefghijklmnopqrstuvwxyz012345"

        for _, masked in scan(f"key is {secret}"):
            assert secret not in masked
            assert len(masked) < len(secret)

    def test_short_values_are_masked_entirely(self) -> None:
        assert mask("abc") == "………"

    async def test_findings_are_reported_but_the_commit_still_happens(
        self, archiver: Archiver, store: SessionStore
    ) -> None:
        """Your call: warn, do not block."""
        await seed(store, "aaa00001", "the key is ghp_abcdefghijklmnopqrstuvwxyz1234")

        result = await archiver.sync()

        assert result.findings
        assert result.commit, "scanning must not stop the archive"

    async def test_the_report_is_written_outside_the_repo(
        self, archiver: Archiver, store: SessionStore, config: ArchiveConfig, tmp_path: Path
    ) -> None:
        """A file naming where every credential lives, inside the repo you may publish,
        is worse than the original leak."""
        await seed(store, "aaa00001", "ghp_abcdefghijklmnopqrstuvwxyz1234")
        await archiver.sync()

        report = tmp_path / "report.json"
        assert report.is_file()
        assert Path(config.path) not in report.parents

    def test_it_scans_tool_call_arguments_too(self) -> None:
        """A key passed to a tool is as exposed as one typed into a prompt."""
        record = {
            "id": 1,
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "terminal",
                        "arguments": '{"command":"curl -H ghp_abcdefghijklmnopqrstuvwxyz1234"}',
                    }
                }
            ],
        }

        assert scan_records("s1", [record])

    def test_a_finding_describes_where_without_saying_what(self) -> None:
        finding = Finding(rule="github_token", session_id="abcd1234", message_id=7, masked="ghp_…34")

        assert "abcd1234" in finding.describe()
        assert "message 7" in finding.describe()


class TestTheSchema:
    async def test_a_new_table_appears_in_an_existing_database(self, tmp_path: Path) -> None:
        """There is no migration mechanism: SCHEMA_VERSION is written and never read,
        and no ALTER TABLE exists anywhere. New *tables* land on an existing database
        because CREATE TABLE IF NOT EXISTS re-runs on open; a new *column* would not,
        and would fail silently on the only database that matters. This is the test that
        keeps the next person honest."""
        path = tmp_path / "s.db"
        store = SessionStore(path)
        await store.open()
        await store.db.execute("DROP TABLE archive_state")
        await store.db.commit()
        await store.close()

        store = SessionStore(path)
        await store.open()
        try:
            async with store.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='archive_state'"
            ) as cursor:
                assert await cursor.fetchone() is not None
        finally:
            await store.close()

    async def test_deleting_a_session_clears_its_cursor(self, store: SessionStore) -> None:
        session = await seed(store, "aaa00001", "one")
        await store.set_archive_cursor(session, 5)

        await store.db.execute("PRAGMA foreign_keys = ON")
        await store.delete_session(session)

        assert await store.archive_cursor(session) == 0


class TestPendingCounts:
    async def test_everything_is_pending_before_the_first_sync(
        self, store: SessionStore
    ) -> None:
        await seed(store, "aaa00001", "one", "two")

        assert await store.pending_archive_count("default") == 2

    async def test_nothing_is_pending_after_it(
        self, archiver: Archiver, store: SessionStore
    ) -> None:
        await seed(store, "aaa00001", "one", "two")
        await archiver.sync()

        assert await store.pending_archive_count("default") == 0


class TestRemoteHandling:
    """A real mismatch happened: `waive archive init` wrote the ssh URL to config while
    `gh repo create` set origin to https (gh honours the user's configured protocol).
    Every sync then logged "remote 'origin' is …, not the configured …" while working
    perfectly. Two lessons, one test each."""

    async def test_an_existing_origin_is_never_repointed(
        self, config: ArchiveConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The behaviour that kept the mismatch harmless. Silently repointing the remote
        of a repo full of someone's history is not a tool's decision to make."""
        repo = ArchiveRepo(config)
        await repo.ensure()
        subprocess.run(
            ["git", "-C", str(repo.root), "remote", "add", "origin",
             "https://github.com/me/archive.git"],
            check=True, capture_output=True,
        )
        config.remote = "git@github.com:me/archive.git"

        await repo.ensure_remote()

        assert git(repo.root, "remote", "get-url", "origin").strip() == (
            "https://github.com/me/archive.git"
        )
        assert "leaving it alone" in caplog.text

    async def test_a_missing_origin_is_added(self, config: ArchiveConfig) -> None:
        repo = ArchiveRepo(config)
        await repo.ensure()
        config.remote = "https://github.com/me/archive.git"

        await repo.ensure_remote()

        assert git(repo.root, "remote", "get-url", "origin").strip() == config.remote

    async def test_no_remote_configured_adds_nothing(self, config: ArchiveConfig) -> None:
        repo = ArchiveRepo(config)
        await repo.ensure()

        await repo.ensure_remote()

        assert "origin" not in git(repo.root, "remote")
