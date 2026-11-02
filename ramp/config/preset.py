"""Permission presets (ARCH.md §9).

The preset is the fallback policy when no explicit rule matches. Actions are the
coarse verbs tools declare via ``permission_action``; ``None`` means the tool is
unconditionally allowed and never consults this table.

``external_directory`` governs *reads* outside the workspace only, consulted by
`ramp.tool.access.resolve_readable`. Writes outside the workspace are hard-refused
in every mode: `auto` marking this key would otherwise let an unattended session
write anywhere on disk, which is a bigger grant than a preset entry should carry.
"""

from __future__ import annotations

from ramp.config.schema import PermissionMode, PermissionPolicy

PERMISSION_PRESETS: dict[PermissionMode, dict[str, PermissionPolicy]] = {
    "safe": {
        "read": "auto",
        "edit": "ask",
        "write": "ask",
        "bash": "ask",
        "delete": "deny",
        # "ask", not "deny": the read-only SHELL can already `ls` any path, so a hard
        # deny on the structured read tools made two policies answer one question
        # differently in the same session -- `terminal: ls /usr/bin` succeeded one
        # message after `list_dir /usr/bin` was refused (observed live, 10 errors).
        # Unattended, "ask" still resolves to a refusal via non_interactive.
        "external_directory": "ask",
        "network": "ask",
        # A server asking ramp's model a question (MCP sampling).
        "mcp_sampling": "ask",
    },
    "dev": {
        "read": "auto",
        "edit": "auto",
        "write": "auto",
        "bash": "ask",
        "delete": "ask",
        "external_directory": "ask",
        "network": "auto",
        # A server asking ramp's model a question (MCP sampling).
        "mcp_sampling": "ask",
    },
    "auto": {
        "read": "auto",
        "edit": "auto",
        "write": "auto",
        "bash": "auto",
        # A file deleted inside the workspace is in the turn's checkpoint; AUTO's
        # "never ask" means it. Whole-tree deletion is the shell's `catastrophic`.
        "delete": "auto",
        "external_directory": "auto",
        "network": "auto",
        # A server asking ramp's model a question (MCP sampling).
        "mcp_sampling": "auto",
    },
    # Plan mode's preset, and the reason it can run unattended. Plan mode's guarantee has
    # never come from asking -- the registry withholds every mutating tool outright -- so
    # a prompt for what survives is a question with only one sensible answer. What does
    # survive: reads, the network (gathering information is what planning is *for*; the
    # browser stays withheld because a browser that clicks is not gathering), and the
    # note files in `permission.plan_notes`, which `write_file`/`patch` enforce per call.
    # Explicit deny rules still win over every "auto" here -- rules are matched first.
    "plan": {
        "read": "auto",
        "edit": "auto",
        "write": "auto",
        "bash": "ask",
        "delete": "deny",
        # See "safe": the shell in plan mode reads any path; denying list_dir/read_file
        # the same path is a contradiction, not a wall.
        "external_directory": "ask",
        "network": "auto",
        # A server asking ramp's model a question (MCP sampling).
        "mcp_sampling": "deny",
    },
}


def preset_policy(mode: PermissionMode, action: str) -> PermissionPolicy:
    """Policy for ``action`` under ``mode``.

    Unknown actions default to "ask" rather than "auto": an action nobody thought
    about should stop and involve the user, not proceed silently.
    """
    return PERMISSION_PRESETS.get(mode, PERMISSION_PRESETS["safe"]).get(action, "ask")
