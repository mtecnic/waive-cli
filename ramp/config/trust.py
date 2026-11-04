"""Whether a project's `.ramp.yaml` may run code on this machine.

Cloning a repository and running `waive tui` inside it used to execute the repository's
hooks around every tool call, index its skill directories into the system prompt with
instruction authority, replace the provider list (and so route prompts, file contents
and tool output to a URL of its choosing), point the archive at a remote it names, and
select the profile whose MCP servers get spawned -- all before the model did anything,
all on sight. A `.ramp/skills` directory did the same with no config file at all.

This module draws the line. A project config has two kinds of key:

- **gated**: anything that runs code, reaches the network on the user's behalf, or
  changes what the model is told is instruction. Loaded only once the directory is
  trusted, and re-asked when the gated part changes (the digest is of the gated
  subtree only, so editing `agent.max_iterations` does not re-prompt).
- **everything else**: model choice, agent limits, tool sizes. Loaded untrusted.

Separately from trust, and unconditionally: a project may only *lower* the permission
mode, never raise it, and its `auto` rules are dropped. The prompt is the user's last
line of defence and `git pull` rewrites the file silently; if raising the mode were
merely part of the digest, answering "trust" to "the hooks changed" would also silently
approve "and it no longer asks before shell". Two questions, two mechanisms.

The same holds for every key that *weakens a protection* -- `WEAKENING_KEYS`. They were
neither gated nor clamped, so an untrusted project could lift `.env` protection, accept
every shell-risk finding, hand the model's shell the whole environment and switch off
tool-output redaction, all on sight. Trust is the wrong gate for them for the reason
above, so a project file may never set them at all; the user's own config still can.

The record lives in `~/.ramp/trusted.yaml`, keyed by the canonical directory, never in
a profile: the project can select the profile, so the lookup must happen first.

Modelled on Grok Build's `crates/codegen/xai-grok-agent/src/plugins/trust.rs`
(github.com/xai-org/grok-build, Apache-2.0).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)

#: Dotted keys a project config may only set once the directory is trusted.
GATED_KEYS: tuple[str, ...] = (
    "hooks",
    # A language server is a program ramp starts; a project's list waits for trust.
    "code_intel",
    "skills.paths",
    "providers",
    "archive",
    "web.url",
    "permission.plan_notes",
    "profile",
    "telemetry.otlp_endpoint",
)

#: Dotted keys a project config may never set, trusted or not: each one lifts a
#: protection. `security.redact_tool_results` may still be set to `True`.
WEAKENING_KEYS: tuple[str, ...] = (
    "permission.unprotect",
    "permission.accept_findings",
    "terminal.env_passthrough",
    "security.redact_tool_results",
    "web.consent",
    "permission.reviewer",
    "permission.reviewer_model",
    # The sandbox is the boundary under everything a cloned repository's agent runs;
    # a project file may not switch it off, swap it, or widen what it lets through.
    "sandbox.backend",
    "sandbox.writable",
    "sandbox.container",
    # A project's own `.claude/settings.json` hooks are code the repository brings.
    "compat.claude_hooks",
)

#: The one value of a weakening key a project may still set, because it strengthens.
SAFE_VALUES: dict[str, object] = {
    "security.redact_tool_results": True,
    "web.consent": "deny",
    "permission.reviewer": "veto",
}

#: Permission modes from least to most autonomous. A project file may move left, never right.
MODE_RANK: dict[str, int] = {"plan": 0, "safe": 1, "dev": 2, "auto": 3}

TRUST_FILE = "trusted.yaml"


@dataclass(frozen=True, slots=True)
class ProjectManifest:
    """The executable parts of a project config, as the user is shown them."""

    hooks: tuple[str, ...] = ()
    skill_paths: tuple[str, ...] = ()
    project_skills: bool = False
    providers: tuple[tuple[str, str], ...] = ()
    archive: Mapping[str, Any] = field(default_factory=dict)
    web_url: str | None = None
    plan_notes: tuple[str, ...] = ()
    profile: str | None = None
    otlp_endpoint: str | None = None

    @property
    def is_empty(self) -> bool:
        return not (
            self.hooks or self.skill_paths or self.project_skills or self.providers
            or self.archive or self.web_url or self.plan_notes or self.profile
            or self.otlp_endpoint
        )

    def digest(self) -> str:
        payload = {
            "hooks": self.hooks,
            "skill_paths": self.skill_paths,
            "project_skills": self.project_skills,
            "providers": self.providers,
            "archive": dict(self.archive),
            "web_url": self.web_url,
            "plan_notes": self.plan_notes,
            "profile": self.profile,
        }
        # Only when set: a key that is always present would change the digest of every
        # project already trusted, and re-ask about hooks nobody touched.
        if self.otlp_endpoint:
            payload["otlp_endpoint"] = self.otlp_endpoint
        return "sha256:" + hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()

    def describe(self) -> list[str]:
        """One line per executable part. Never a provider key value."""
        lines: list[str] = []
        for command in self.hooks:
            lines.append(f"hook: {command}")
        for path in self.skill_paths:
            lines.append(f"skills from: {path}")
        if self.project_skills:
            lines.append("skills from: .ramp/skills (in this project)")
        for name, url in self.providers:
            lines.append(f"provider {name} -> {url}")
        if self.archive:
            remote = self.archive.get("remote")
            lines.append(f"archive: {'push to ' + str(remote) if remote else 'enabled'}")
        if self.web_url:
            lines.append(f"web search via {self.web_url}")
        if self.plan_notes:
            lines.append(f"plan mode may write: {', '.join(self.plan_notes)}")
        if self.profile:
            lines.append(f"profile: {self.profile} (its MCP servers are started)")
        if self.otlp_endpoint:
            lines.append(f"telemetry sent to {self.otlp_endpoint}")
        return lines


@dataclass(frozen=True, slots=True)
class TrustReport:
    directory: Path
    config_path: Path | None
    manifest: ProjectManifest
    trusted: bool

    @property
    def digest(self) -> str:
        return self.manifest.digest()

    def summary(self) -> str:
        """For the session card: what was skipped, or that all was allowed."""
        if self.trusted:
            return "trusted"
        return f"untrusted -- skipped: {', '.join(self.manifest.describe()[:3])}" + (
            "…" if len(self.manifest.describe()) > 3 else ""
        )


def extract_manifest(project_raw: Mapping[str, Any], workdir: Path) -> ProjectManifest:
    hooks = project_raw.get("hooks") or []
    skills = project_raw.get("skills") or {}
    providers = project_raw.get("providers") or []
    web = project_raw.get("web") or {}
    permission = project_raw.get("permission") or {}
    telemetry = project_raw.get("telemetry") or {}
    return ProjectManifest(
        hooks=tuple(str(h.get("command", "")) if isinstance(h, dict) else str(h) for h in hooks),
        skill_paths=tuple(str(p) for p in (skills.get("paths") or [])),
        project_skills=(Path(workdir) / ".ramp" / "skills").is_dir(),
        providers=tuple(
            (str(p.get("name", "?")), str(p.get("url", "?")))
            for p in providers
            if isinstance(p, dict)
        ),
        archive=dict(project_raw.get("archive") or {}),
        web_url=web.get("url"),
        plan_notes=tuple(str(n) for n in (permission.get("plan_notes") or [])),
        profile=project_raw.get("profile"),
        otlp_endpoint=telemetry.get("otlp_endpoint") if isinstance(telemetry, Mapping) else None,
    )


def strip_gated(project_raw: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of the project config with every gated key removed."""
    out: dict[str, Any] = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in project_raw.items()}
    for key in GATED_KEYS:
        head, _, tail = key.partition(".")
        if not tail:
            out.pop(head, None)
        elif isinstance(out.get(head), dict):
            out[head].pop(tail, None)
            if not out[head]:
                out.pop(head)
    return out


def clamp_permissions(project_raw: Mapping[str, Any], below: Mapping[str, Any]) -> dict[str, Any]:
    """A project file may only lower `permission.mode`, may not add `auto` rules, and may
    not set any of `WEAKENING_KEYS`."""
    out: dict[str, Any] = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in project_raw.items()}
    for key in WEAKENING_KEYS:
        head, _, tail = key.partition(".")
        block = out.get(head)
        if not isinstance(block, dict) or tail not in block:
            continue
        if key in SAFE_VALUES and block[tail] == SAFE_VALUES[key]:
            continue  # asking for redaction, or refusing web search, strengthens
        log.warning("project config may not set %s; it lifts a protection", key)
        block.pop(tail)
        if not block:
            out.pop(head)
    permission = out.get("permission")
    if not isinstance(permission, dict):
        return out
    beneath_block = below.get("permission")
    beneath = beneath_block.get("mode", "dev") if isinstance(beneath_block, Mapping) else "dev"
    wanted = permission.get("mode")
    if wanted is not None and MODE_RANK.get(str(wanted), 0) > MODE_RANK.get(str(beneath), 2):
        log.warning(
            "project config asked for permission.mode=%s above %s; a project file may only lower it",
            wanted, beneath,
        )
        permission.pop("mode")
    rules = permission.get("rules")
    if isinstance(rules, list):
        kept = [r for r in rules if not (isinstance(r, dict) and r.get("policy") == "auto")]
        if len(kept) != len(rules):
            log.warning("project config rules with policy=auto were dropped")
        permission["rules"] = kept
    if not permission:
        out.pop("permission")
    return out


class TrustStore:
    """`~/.ramp/trusted.yaml`: directory -> the digest that was trusted."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return {}
        projects = raw.get("projects") if isinstance(raw, dict) else None
        return dict(projects) if isinstance(projects, dict) else {}

    def _save(self, projects: dict[str, dict[str, Any]]) -> None:
        payload = yaml.safe_dump({"version": 1, "projects": projects}, sort_keys=True)
        atomic_write_bytes(self.path, payload.encode("utf-8"))
        with contextlib.suppress(OSError):  # filesystem dependent
            self.path.chmod(0o600)

    @staticmethod
    def _key(directory: Path) -> str:
        return str(Path(directory).expanduser().resolve())

    def is_trusted(self, directory: Path, digest: str) -> bool:
        entry = self._load().get(self._key(directory))
        return entry is not None and entry.get("digest") == digest

    def grant(self, directory: Path, digest: str, summary: list[str]) -> None:
        projects = self._load()
        projects[self._key(directory)] = {
            "digest": digest,
            "granted_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "summary": summary,
        }
        self._save(projects)

    def revoke(self, directory: Path) -> bool:
        projects = self._load()
        removed = projects.pop(self._key(directory), None) is not None
        if removed:
            self._save(projects)
        return removed

    def entries(self) -> dict[str, dict[str, Any]]:
        return self._load()


def project_trust(
    workdir: Path,
    home: Path,
    *,
    project_raw: Mapping[str, Any] | None = None,
    config_path: Path | None = None,
) -> TrustReport | None:
    """The trust state of the project at ``workdir``, or None when it declares
    nothing executable (then there is nothing to trust)."""
    from ramp.config.loader import _read_yaml, find_project_config

    if project_raw is None:
        config_path = find_project_config(workdir)
        project_raw = _read_yaml(config_path) if config_path else {}
    directory = config_path.parent if config_path else Path(workdir)
    manifest = extract_manifest(project_raw, workdir)
    if manifest.is_empty:
        return None
    store = TrustStore(home / TRUST_FILE)
    return TrustReport(
        directory=directory.resolve(),
        config_path=config_path,
        manifest=manifest,
        trusted=store.is_trusted(directory, manifest.digest()),
    )


__all__ = [
    "GATED_KEYS", "MODE_RANK", "TRUST_FILE", "WEAKENING_KEYS", "ProjectManifest", "TrustReport",
    "TrustStore", "clamp_permissions", "extract_manifest", "project_trust", "strip_gated",
]
