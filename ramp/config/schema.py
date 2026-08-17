"""Typed configuration model (ARCH.md §8).

Pydantic is used for validation and defaults only -- loading, layering and env
overlay happen in ``loader.py``. Keeping the model dumb makes it safe to construct in
tests without touching the filesystem.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

PermissionPolicy = Literal["auto", "ask", "deny"]
PermissionMode = Literal["safe", "dev", "auto"]


class ProviderConfig(BaseModel):
    name: str
    url: str
    api_key: str | None = None
    timeout: int = 120
    streaming: bool = True
    # Optional override; normally discovered from /v1/models -> max_model_len.
    context_window: int | None = None

    @field_validator("url")
    @classmethod
    def _normalise_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            value = f"http://{value}"
        return value


class DiscoveryConfig(BaseModel):
    auto_scan: bool = False
    scan_hosts: list[str] = Field(default_factory=lambda: ["127.0.0.1"])
    scan_ports: list[int] = Field(default_factory=lambda: [11434, 8080, 8000, 5173, 1234])
    ttl_seconds: int = 300
    probe_timeout: float = 2.0


class ModelConfig(BaseModel):
    default: str | None = None
    fallback_chain: list[str] = Field(default_factory=list)
    # Smaller/faster model used for compaction summaries; None -> use default.
    compaction_model: str | None = None


class PermissionRuleConfig(BaseModel):
    action: str
    policy: PermissionPolicy
    path_pattern: str | None = None


class PermissionConfig(BaseModel):
    mode: PermissionMode = "dev"
    rules: list[PermissionRuleConfig] = Field(default_factory=list)


class AgentConfig(BaseModel):
    max_iterations: int = 50
    doom_threshold: int = 3
    doom_window: int = 5
    compaction_threshold: float = 0.85
    # Reserve headroom so a compaction summary itself cannot overflow the window.
    compaction_reserve_tokens: int = 4096
    max_parallel_tools: int = 4
    # Subagents are bounded harder than the parent, but exploring a large codebase
    # legitimately takes steps -- too tight and every subagent ends on its cap.
    subagent_max_iterations: int = 30
    max_subagents: int = 3
    checkpoint_enabled: bool = True


class HookConfig(BaseModel):
    event: str
    command: str
    tools: list[str] = Field(default_factory=list)
    block_on_failure: bool = False
    timeout: float = 30.0


class ToolConfig(BaseModel):
    max_result_chars: int = 8192
    check_ttl_seconds: float = 30.0
    check_grace_seconds: float = 60.0
    disabled: list[str] = Field(default_factory=list)
    # Toolset groups to enable. Empty means every tool (see tool/packs.py).
    packs: list[str] = Field(default_factory=list)


class TerminalConfig(BaseModel):
    default_timeout: int = 120
    max_timeout: int = 600
    max_output_bytes: int = 1024 * 1024
    persist_env: bool = True


class WebConfig(BaseModel):
    """Live web access through a Sorted instance (waive.online)."""

    enabled: bool = True
    url: str = "https://waive.online/sorted"
    timeout: float = 15.0


class SkillConfig(BaseModel):
    # Extra directories to read skills from, beyond the project and profile dirs.
    # Point this at ~/.claude/skills, ~/.openclaw/skills, or any corpus on disk.
    paths: list[Path] = Field(default_factory=list)
    # How much of the system prompt the skill index may occupy. Past this the index
    # degrades to bare names rather than dropping skills the model would never then ask
    # for -- but names alone lose the routing signal, so the default is sized for the
    # real case rather than the packaged one: ~31 shipped skills plus a user corpus of
    # a dozen came to 3.1 KB, which the first default of 2500 silently truncated.
    index_budget: int = 4000


class TuiConfig(BaseModel):
    theme: str = "dark"
    show_tokens: bool = True
    show_reasoning: bool = True
    # After a turn, ask the model what to suggest typing next. One small extra call per
    # turn, so it is a switch.
    suggest_next: bool = True
    # How much room the transcript is given. "auto" follows the terminal height, so a
    # split pane tightens up on its own and going full screen relaxes again.
    density: Literal["compact", "normal", "airy", "auto"] = "auto"


class Config(BaseModel):
    model: ModelConfig = Field(default_factory=ModelConfig)
    providers: list[ProviderConfig] = Field(default_factory=list)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    permission: PermissionConfig = Field(default_factory=PermissionConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    tool: ToolConfig = Field(default_factory=ToolConfig)
    hooks: list[HookConfig] = Field(default_factory=list)
    terminal: TerminalConfig = Field(default_factory=TerminalConfig)
    skills: SkillConfig = Field(default_factory=SkillConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    tui: TuiConfig = Field(default_factory=TuiConfig)

    profile: str = "default"
    workdir: Path | None = None

    model_config = {"extra": "forbid"}

    def provider_by_name(self, name: str) -> ProviderConfig | None:
        return next((p for p in self.providers if p.name == name), None)

    def resolve_model_ref(self, ref: str) -> tuple[str, str]:
        """Split a ``provider/model`` reference.

        Model IDs frequently contain slashes (``/app/models/unsloth--Qwen3.8-27B``),
        so only the first segment is treated as the provider name.
        """
        provider, sep, model = ref.partition("/")
        if not sep:
            raise ValueError(f"model reference {ref!r} must be 'provider/model'")
        return provider, model
