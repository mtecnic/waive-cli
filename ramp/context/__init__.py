"""System prompt assembly: memory, skills, project files, workspace (ARCH.md §5)."""

from ramp.context.builder import ContextBuilder, PromptParts
from ramp.context.memory import MemoryStore
from ramp.context.prompt import build_base_prompt, format_section
from ramp.context.skills import Skill, SkillManager
from ramp.context.workspace import WorkspaceSnapshot, snapshot

__all__ = [
    "ContextBuilder",
    "MemoryStore",
    "PromptParts",
    "Skill",
    "SkillManager",
    "WorkspaceSnapshot",
    "build_base_prompt",
    "format_section",
    "snapshot",
]
