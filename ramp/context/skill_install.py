"""Getting a skill from the world onto this machine: `waive skills add`.

A source is a GitHub `owner/repo[/sub/path][#ref]`, a git URL, a URL to one `SKILL.md`,
or a local path. It is fetched into a staging directory (a shallow clone through
`ramp/util/git.py`, the one place git is spawned), the skills in it are found with
the loader's own rule for what a skill is, each is scanned by the guard, and the ones
the user says yes to are copied -- always as `<skills_dir>/<name>/SKILL.md`, whatever
form the source used, so removal and update have one shape to deal with.

What was installed is recorded in `<skills_dir>/installed.json`: the source, the
commit, a content hash, and the rule ids the scan raised. Not in the skill's own
frontmatter, so the file stays byte-identical to upstream and `update` can tell a
changed skill from an unchanged one by hash. The manifest's `path` is checked to be
exactly the name on every read and write; hermes-agent's lockfile once let a crafted
path aim `rmtree` outside the skills directory, and that is the one refusal here that
is not a finding.

The install sequence -- fetch, scan, show, confirm, install -- follows Hermes Agent's
`tools/skills_hub_install.py` (github.com/NousResearch/hermes-agent, MIT).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx

from ramp.context.skill_guard import Finding, scan_skill
from ramp.context.skills import NAME_PATTERN, Skill, iter_skill_files, parse_skill
from ramp.util import secrets
from ramp.util.fs import atomic_write_bytes
from ramp.util.git import GitError, run_git
from ramp.util.log import get_logger

log = get_logger(__name__)

GITHUB = "https://github.com/"
MANIFEST_NAME = "installed.json"
CLONE_TIMEOUT = 180.0
#: A single-file source is capped here; a skill is prose, not a payload.
MAX_HTTP_BYTES = 1024 * 1024

HttpGet = Callable[[str], Awaitable[bytes]]
SourceKind = Literal["github", "git", "http", "local"]


class SkillInstallError(Exception):
    """A source that cannot be resolved, fetched or installed. The message is safe to
    print: URLs in it have been through `secrets.redact`."""


@dataclass(frozen=True, slots=True)
class Source:
    kind: SourceKind
    url: str
    subpath: str = ""
    ref: str = ""
    #: What the user typed, credentials masked. For the card and the manifest.
    spec: str = ""

    def describe(self) -> str:
        where = self.spec or self.url
        return f"{where} @ {self.ref}" if self.ref else where


@dataclass(slots=True)
class Fetched:
    root: Path
    commit: str = ""
    files: int = 0
    size: int = 0


@dataclass(slots=True)
class Candidate:
    name: str
    root: Path
    skill: Skill

    @property
    def files(self) -> list[str]:
        if self.root.is_file():
            return [self.root.name]
        return sorted(
            p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()
        )


@dataclass(slots=True)
class Installed:
    name: str
    source: dict[str, str]
    commit: str
    path: str
    content_hash: str
    installed_at: str
    updated_at: str
    findings: list[str] = field(default_factory=list)


_OWNER_REPO = re.compile(
    r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?(?:/(?P<sub>[^#]*))?(?:#(?P<ref>[^#]+))?$"
)
_GITHUB_URL = re.compile(
    r"^https?://(?:www\.)?github\.com/(?P<owner>[^/]+)/(?P<repo>[^/#]+?)(?:\.git)?"
    r"(?:/tree/(?P<ref>[^/]+)(?:/(?P<sub>[^#]*))?)?/?(?:#(?P<frag>[^#]+))?$"
)


def resolve_source(spec: str, *, github_base: str = GITHUB) -> Source:
    """What the user typed, as a fetchable source. Order matters: a path that exists
    wins over anything that merely looks like `owner/repo`."""
    text = spec.strip()
    if not text:
        raise SkillInstallError("no source given")
    masked = secrets.redact(text)

    candidate = Path(text).expanduser()
    if text.startswith(("./", "../", "/", "~")) or candidate.exists():
        if not candidate.exists():
            raise SkillInstallError(f"no such path: {masked}")
        if candidate.is_file() and candidate.suffix.lower() != ".md":
            raise SkillInstallError(f"{masked} is a file but not a .md skill")
        return Source("local", str(candidate.resolve()), spec=masked)

    match = _GITHUB_URL.match(text)
    if match:
        return Source(
            "github",
            f"{github_base}{match['owner']}/{match['repo']}.git",
            subpath=(match["sub"] or "").strip("/"),
            ref=match["ref"] or match["frag"] or "",
            spec=masked,
        )
    if re.match(r"^https?://", text, re.IGNORECASE):
        base, _, ref = text.partition("#")
        if urlsplit(base).path.lower().endswith(".md"):
            return Source("http", base, spec=masked)
        if base.lower().endswith(".git"):
            return Source("git", base, ref=ref, spec=masked)
        raise SkillInstallError(f"{masked}: a URL must end in .git or name a .md file")
    if re.match(r"^(?:git@|ssh://|git://)", text):
        base, _, ref = text.partition("#")
        return Source("git", base, ref=ref, spec=masked)

    match = _OWNER_REPO.match(text)
    if match and "/" in text and not text.startswith("."):
        return Source(
            "github",
            f"{github_base}{match['owner']}/{match['repo']}.git",
            subpath=(match["sub"] or "").strip("/"),
            ref=match["ref"] or "",
            spec=masked,
        )
    raise SkillInstallError(f"not a repo, URL, or path: {masked}")


def validate_name(name: str) -> str:
    lowered = name.strip().lower()
    if not NAME_PATTERN.match(lowered) or ".." in lowered or ":" in lowered:
        raise SkillInstallError(
            f"{name!r} is not a usable skill name (lowercase letters, digits, - and _)"
        )
    return lowered


def content_hash(root: Path) -> str:
    """sha256 over sorted relative paths and their bytes."""
    digest = hashlib.sha256()
    paths = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
    for path in paths:
        rel = path.name if root.is_file() else path.relative_to(root).as_posix()
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


class Manifest:
    """`installed.json`: what `waive skills add` put here, by name."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Installed]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = payload.get("skills") if isinstance(payload, dict) else None
        out: dict[str, Installed] = {}
        for name, raw in (entries or {}).items():
            if not isinstance(raw, dict):
                continue
            try:
                entry = Installed(**raw)
            except TypeError:
                continue
            if entry.path != name or not NAME_PATTERN.match(name):
                log.warning("skill manifest entry %r has a path that is not its name; ignored", name)
                continue
            out[name] = entry
        return out

    def get(self, name: str) -> Installed | None:
        return self.load().get(name)

    def record(self, entry: Installed) -> None:
        if entry.path != entry.name:
            raise SkillInstallError("a manifest entry's path must be its name")
        entries = self.load()
        entries[entry.name] = entry
        self._write(entries)

    def forget(self, name: str) -> None:
        entries = self.load()
        entries.pop(name, None)
        self._write(entries)

    def _write(self, entries: dict[str, Installed]) -> None:
        payload = {"version": 1, "skills": {n: asdict(e) for n, e in sorted(entries.items())}}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.path, (json.dumps(payload, indent=2) + "\n").encode())


async def _default_http_get(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, max_redirects=5) as client:
        response = await client.get(url)
        response.raise_for_status()
        if len(response.content) > MAX_HTTP_BYTES:
            raise SkillInstallError(f"{secrets.redact(url)} is larger than {MAX_HTTP_BYTES} bytes")
        return response.content


class Installer:
    """Fetch, discover, scan, copy, record. Stateless between calls; the manifest is
    the state."""

    def __init__(
        self,
        skills_dir: Path,
        staging_root: Path,
        *,
        github_base: str = GITHUB,
        http_get: HttpGet | None = None,
    ) -> None:
        self.skills_dir = skills_dir
        self.staging_root = staging_root
        self.github_base = github_base
        self.http_get = http_get or _default_http_get
        self.manifest = Manifest(skills_dir / MANIFEST_NAME)

    def resolve(self, spec: str) -> Source:
        return resolve_source(spec, github_base=self.github_base)

    async def fetch(self, source: Source) -> Fetched:
        """The source's contents in a fresh staging directory. The caller removes it
        with `discard`, in a `finally`."""
        staging = self.staging_root / uuid.uuid4().hex
        staging.mkdir(parents=True, exist_ok=True)
        try:
            if source.kind == "local":
                return _measure(Fetched(root=Path(source.url)))
            if source.kind == "http":
                data = await self.http_get(source.url)
                name = Path(urlsplit(source.url).path).name or "skill.md"
                (staging / name).write_bytes(data)
                return _measure(Fetched(root=staging))
            dest = staging / "repo"
            await _clone(source, dest)
            commit = (await run_git(dest, "rev-parse", "HEAD")).strip()
            return _measure(Fetched(root=dest, commit=commit))
        except (GitError, httpx.HTTPError, OSError) as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise SkillInstallError(f"could not fetch {source.describe()}: {secrets.redact(str(exc))}") from exc

    def discard(self, fetched: Fetched) -> None:
        """Remove the staging directory a fetch created; a local source is left alone."""
        if fetched.root.is_relative_to(self.staging_root):
            top = self.staging_root / fetched.root.relative_to(self.staging_root).parts[0]
            shutil.rmtree(top, ignore_errors=True)

    def discover(self, fetched: Fetched, source: Source) -> list[Candidate]:
        """The skills in what was fetched. A subpath naming one skill yields one."""
        root = fetched.root
        if source.subpath:
            root = root / source.subpath
            if not root.exists():
                raise SkillInstallError(f"{source.subpath!r} is not in {source.describe()}")
        if root.is_file():
            return [self._candidate(root)]
        if (root / "SKILL.md").is_file():
            return [self._candidate(root / "SKILL.md")]
        # A README in a corpus is not a skill and not an error; the loader says which.
        found = [parse_skill(path) for path in iter_skill_files(root)]
        return [self._candidate(s.path) for s in found if s is not None and s.path is not None]

    def _candidate(self, path: Path) -> Candidate:
        skill = parse_skill(path)
        if skill is None:
            raise SkillInstallError(f"{path.name} is not a skill: no name or description")
        root = path.parent if path.name.upper() == "SKILL.MD" else path
        return Candidate(name=validate_name(skill.name), root=root, skill=skill)

    def scan(self, candidate: Candidate) -> list[Finding]:
        return scan_skill(candidate.root)

    def collision(self, name: str, other_dirs: Sequence[Path]) -> str:
        """A notice for the card when the name is already taken. Empty when it is not."""
        installed = self.manifest.get(name)
        if installed is not None:
            return (
                f"already installed from {installed.source.get('spec') or '?'} "
                f"({installed.commit[:7] or 'no commit'}); --force replaces it, or `waive skills update {name}`"
            )
        if (self.skills_dir / f"{name}.md").is_file():
            return f"{name}.md exists in the profile (written by skill_write); --force replaces it"
        if (self.skills_dir / name / "SKILL.md").is_file():
            return f"{name} exists in the profile; --force replaces it"
        for directory in other_dirs:
            for path in (directory / f"{name}.md", directory / name / "SKILL.md"):
                if path.is_file():
                    skill = parse_skill(path)
                    detail = f" -- {skill.description}" if skill and skill.description else ""
                    return f"shadows {name} in {directory}{detail}"
        return ""

    def install(
        self,
        candidate: Candidate,
        source: Source,
        fetched: Fetched,
        findings: Sequence[Finding],
        *,
        force: bool = False,
    ) -> Installed:
        dest = self.skills_dir / candidate.name
        flat = self.skills_dir / f"{candidate.name}.md"
        if (dest.exists() or flat.exists()) and not force:
            raise SkillInstallError(f"{candidate.name} is already here; pass --force to replace it")

        staged = dest.with_name(f".{candidate.name}.new")
        shutil.rmtree(staged, ignore_errors=True)
        if candidate.root.is_file():
            staged.mkdir(parents=True)
            shutil.copyfile(candidate.root, staged / "SKILL.md")
        else:
            _copy_tree(candidate.root, staged)
        # Nothing is half-deleted while the new copy is missing.
        shutil.rmtree(dest, ignore_errors=True)
        flat.unlink(missing_ok=True)
        staged.rename(dest)

        now = datetime.now(UTC).isoformat(timespec="seconds")
        previous = self.manifest.get(candidate.name)
        entry = Installed(
            name=candidate.name,
            source={"kind": source.kind, "url": secrets.redact(source.url), "subpath": source.subpath,
                    "ref": source.ref, "spec": source.spec},
            commit=fetched.commit,
            path=candidate.name,
            content_hash=content_hash(dest),
            installed_at=previous.installed_at if previous else now,
            updated_at=now,
            findings=sorted({f.rule for f in findings}),
        )
        self.manifest.record(entry)
        return entry

    def remove(self, name: str) -> Path:
        name = validate_name(name)
        target = (self.skills_dir / name).resolve()
        if not target.is_relative_to(self.skills_dir.resolve()) or target == self.skills_dir.resolve():
            raise SkillInstallError(f"refusing to remove {name}: outside the skills directory")
        if target.is_dir():
            shutil.rmtree(target)
        flat = self.skills_dir / f"{name}.md"
        flat.unlink(missing_ok=True)
        self.manifest.forget(name)
        return target

    async def refetch(self, entry: Installed) -> tuple[Source, Fetched, Candidate]:
        """The recorded source again, for `update`."""
        source = Source(
            kind=entry.source.get("kind", "github"),  # type: ignore[arg-type]
            url=entry.source.get("url", ""),
            subpath=entry.source.get("subpath", ""),
            ref=entry.source.get("ref", ""),
            spec=entry.source.get("spec", ""),
        )
        fetched = await self.fetch(source)
        try:
            candidates = self.discover(fetched, source)
        except SkillInstallError:
            self.discard(fetched)
            raise
        match = next((c for c in candidates if c.name == entry.name), None)
        if match is None:
            self.discard(fetched)
            raise SkillInstallError(f"{entry.name} is no longer in {source.describe()}")
        return source, fetched, match


async def _clone(source: Source, dest: Path) -> None:
    ref = source.ref
    args = ["clone", "--depth", "1", "--no-tags", "--single-branch"]
    if ref and not _looks_like_sha(ref):
        args += ["--branch", ref]
    try:
        await run_git(dest.parent, *args, "--", source.url, str(dest), timeout=CLONE_TIMEOUT)
    except GitError:
        if not ref or _looks_like_sha(ref):
            raise
        # A ref that is not a branch or tag name: a sha, or something `--branch` cannot
        # take. Clone the default, then fetch it by name.
        await run_git(dest.parent, "clone", "--depth", "1", "--no-tags", "--", source.url, str(dest), timeout=CLONE_TIMEOUT)
        await run_git(dest, "fetch", "--depth", "1", "origin", ref, timeout=CLONE_TIMEOUT)
        await run_git(dest, "checkout", "--quiet", "FETCH_HEAD")
        return
    if ref and _looks_like_sha(ref):
        await run_git(dest, "fetch", "--depth", "1", "origin", ref, timeout=CLONE_TIMEOUT)
        await run_git(dest, "checkout", "--quiet", "FETCH_HEAD")


def _looks_like_sha(ref: str) -> bool:
    """A full sha. A remote will not serve an abbreviated one, so a short sha is
    treated as a branch name and fails with git's own message."""
    return bool(re.fullmatch(r"[0-9a-f]{40}", ref))


def _measure(fetched: Fetched) -> Fetched:
    root = fetched.root
    files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts]
    fetched.files = len(files)
    fetched.size = sum(p.stat().st_size for p in files)
    return fetched


def _copy_tree(src: Path, dest: Path) -> None:
    """Copy a staged skill, refusing anything that resolves outside it.

    `copytree(symlinks=False)` would follow a symlink to wherever it points; the guard
    reports one as a finding, but a finding is advice and this is a copy of files off
    the disk into the profile, so the copy itself checks. This is the one refusal.
    """
    real_src = src.resolve()
    for path in src.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(real_src):
            raise SkillInstallError(
                f"{path.relative_to(src).as_posix()} points outside the skill; not installing"
            )
    shutil.copytree(
        src,
        dest,
        symlinks=False,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".DS_Store", "*.pyc"),
    )


__all__ = [
    "Candidate",
    "Fetched",
    "Installed",
    "Installer",
    "Manifest",
    "SkillInstallError",
    "Source",
    "content_hash",
    "resolve_source",
    "validate_name",
]
