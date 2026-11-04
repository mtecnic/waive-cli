"""Plugins: one directory that brings skills, hooks and MCP servers together.

    my-plugin/
      ramp-plugin.yaml
      skills/<skill>/SKILL.md
      bin/check.sh

    # ramp-plugin.yaml
    name: my-plugin
    version: 1.2.0
    description: Formatting and review for our monorepo
    skills: skills                       # a directory of skills (default: skills/)
    hooks:
      - event: post_tool
        tools: [patch, write_file]
        command: "${PLUGIN_DIR}/bin/format.sh {path}"
    mcp_servers:
      - name: tickets
        command: "${PLUGIN_DIR}/bin/tickets-mcp"

`waive plugins add <source>` fetches it (owner/repo, a git URL, or a path -- the same
sources `waive skills add` takes), runs the skill guard over every skill and over every
hook and server command, shows what it would add, and installs it into
`~/.ramp/plugins/<name>` only when you say so. Installed plugins count as your own
configuration: a plugin is code you chose to run, like a hook in `~/.ramp/config.yaml`,
and `waive doctor` lists what each one adds.

No marketplace server: a plugin is a git repository, pinned at the commit it was
installed from, and `waive plugins update` shows the new commit's findings before it
replaces the old one.
"""

from __future__ import annotations

import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ramp.context.skill_guard import Finding, scan_skill, scan_text
from ramp.util.fs import atomic_write_bytes

MANIFEST = "ramp-plugin.yaml"
INDEX = "plugins.yaml"
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class PluginError(Exception):
    pass


@dataclass(slots=True)
class Plugin:
    name: str
    root: Path
    version: str = ""
    description: str = ""
    skills_dir: Path | None = None
    hooks: list[dict[str, Any]] = field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)
    source: str = ""
    commit: str = ""
    enabled: bool = True

    def skill_names(self) -> list[str]:
        if self.skills_dir is None or not self.skills_dir.is_dir():
            return []
        return sorted(
            p.name for p in self.skills_dir.iterdir()
            if (p.is_dir() and (p / "SKILL.md").is_file()) or p.suffix == ".md"
        )

    def describe(self) -> list[str]:
        lines = [f"{self.name} {self.version}".strip() + (f" — {self.description}" if self.description else "")]
        if names := self.skill_names():
            lines.append(f"  skills: {', '.join(names)}")
        for hook in self.hooks:
            tools = f" [{', '.join(hook.get('tools') or [])}]" if hook.get("tools") else ""
            lines.append(f"  hook {hook.get('event')}{tools}: {hook.get('command')}")
        for server in self.mcp_servers:
            lines.append(f"  MCP server {self.server_name(server)}: {server.get('command') or server.get('url')}")
        return lines

    def server_name(self, server: dict[str, Any]) -> str:
        return f"{self.name}-{server.get('name', 'server')}"

    def expand(self, text: str) -> str:
        return text.replace("${PLUGIN_DIR}", shlex.quote(str(self.root)))


def read_manifest(root: Path) -> Plugin:
    path = root / MANIFEST
    if not path.is_file():
        raise PluginError(f"no {MANIFEST} in {root}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise PluginError(f"{MANIFEST} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PluginError(f"{MANIFEST} must be a mapping")
    name = str(data.get("name") or "")
    if not NAME.match(name):
        raise PluginError(f"plugin name {name!r} must be lower-case letters, digits, - and _")
    skills = root / str(data.get("skills") or "skills")
    hooks = [h for h in data.get("hooks") or [] if isinstance(h, dict) and h.get("event") and h.get("command")]
    servers = [
        s for s in data.get("mcp_servers") or []
        if isinstance(s, dict) and s.get("name") and (s.get("command") or s.get("url"))
    ]
    return Plugin(
        name=name, root=root, version=str(data.get("version") or ""),
        description=str(data.get("description") or ""),
        skills_dir=skills if skills.is_dir() else None, hooks=hooks, mcp_servers=servers,
    )


def scan(plugin: Plugin) -> list[Finding]:
    """The skill guard over every skill, hook command and server command."""
    findings: list[Finding] = []
    if plugin.skills_dir is not None:
        for name in plugin.skill_names():
            target = plugin.skills_dir / name
            if target.is_dir():
                findings += scan_skill(target)
            else:
                findings += scan_text(target.read_text(encoding="utf-8", errors="replace"), str(target.name))
    for index, hook in enumerate(plugin.hooks):
        findings += scan_text(str(hook.get("command", "")), f"{MANIFEST} hook {index + 1}")
    for server in plugin.mcp_servers:
        command = " ".join([str(server.get("command", "")), *map(str, server.get("args") or [])])
        findings += scan_text(command, f"{MANIFEST} server {server.get('name')}")
    return findings


class PluginStore:
    """`~/.ramp/plugins/<name>/` and the index of what is installed."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _index(self) -> dict[str, dict[str, Any]]:
        try:
            data = yaml.safe_load((self.root / INDEX).read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, index: dict[str, dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.root / INDEX, yaml.safe_dump(index, sort_keys=True).encode())

    def installed(self, *, enabled_only: bool = False) -> list[Plugin]:
        out: list[Plugin] = []
        for name, entry in sorted(self._index().items()):
            try:
                plugin = read_manifest(self.root / name)
            except PluginError:
                continue
            plugin.source = str(entry.get("source", ""))
            plugin.commit = str(entry.get("commit", ""))
            plugin.enabled = bool(entry.get("enabled", True))
            if plugin.enabled or not enabled_only:
                out.append(plugin)
        return out

    def find(self, name: str) -> Plugin | None:
        """The installed plugin called ``name``, enabled or not."""
        return {plugin.name: plugin for plugin in self.installed()}.get(name)

    def install(self, fetched: Path, *, source: str, commit: str) -> Plugin:
        plugin = read_manifest(fetched)
        target = self.root / plugin.name
        staging = self.root / f".{plugin.name}.new"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(fetched, staging, ignore=shutil.ignore_patterns(".git"))
        shutil.rmtree(target, ignore_errors=True)
        staging.rename(target)
        index = self._index()
        index[plugin.name] = {"source": source, "commit": commit, "enabled": True, "version": plugin.version}
        self._write(index)
        installed = self.find(plugin.name)
        assert installed is not None
        return installed

    def set_enabled(self, name: str, enabled: bool) -> None:
        index = self._index()
        if name not in index:
            raise PluginError(f"no plugin named {name!r}")
        index[name]["enabled"] = enabled
        self._write(index)

    def remove(self, name: str) -> None:
        index = self._index()
        if name not in index:
            raise PluginError(f"no plugin named {name!r}")
        del index[name]
        self._write(index)
        shutil.rmtree(self.root / name, ignore_errors=True)


def plugin_hooks(plugins: list[Plugin]) -> list[dict[str, Any]]:
    """Every enabled plugin's hooks, `${PLUGIN_DIR}` expanded, as hook config dicts."""
    return [
        {**hook, "command": plugin.expand(str(hook["command"]))}
        for plugin in plugins
        for hook in plugin.hooks
    ]


def plugin_servers(plugins: list[Plugin]) -> list[Any]:
    """Every enabled plugin's MCP servers, named `<plugin>-<server>`."""
    from ramp.mcp.client import MCPServerConfig

    out = []
    for plugin in plugins:
        for server in plugin.mcp_servers:
            out.append(
                MCPServerConfig(
                    name=plugin.server_name(server),
                    command=plugin.expand(str(server.get("command") or "")),
                    args=[plugin.expand(str(a)) for a in server.get("args") or []],
                    env={str(k): plugin.expand(str(v)) for k, v in (server.get("env") or {}).items()},
                    url=str(server["url"]) if server.get("url") else None,
                )
            )
    return out


__all__ = ["Plugin", "PluginError", "PluginStore", "plugin_hooks", "plugin_servers", "read_manifest", "scan"]
