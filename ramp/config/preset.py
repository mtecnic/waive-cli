"""Permission presets (ARCH.md §9).

The preset is the fallback policy when no explicit rule matches. Actions are the
coarse verbs tools declare via ``permission_action``; ``None`` means the tool is
unconditionally allowed and never consults this table.
"""

from __future__ import annotations

from ramp.config.schema import PermissionMode, PermissionPolicy

# Every action a builtin tool can declare. A tool declaring an action absent from
# this set is a programming error and is treated as "ask" (see manager.py).
ACTIONS = ("read", "edit", "write", "bash", "delete", "external_directory", "network")

PERMISSION_PRESETS: dict[PermissionMode, dict[str, PermissionPolicy]] = {
    "safe": {
        "read": "auto",
        "edit": "ask",
        "write": "ask",
        "bash": "ask",
        "delete": "deny",
        "external_directory": "deny",
        "network": "ask",
    },
    "dev": {
        "read": "auto",
        "edit": "auto",
        "write": "auto",
        "bash": "ask",
        "delete": "ask",
        "external_directory": "ask",
        "network": "auto",
    },
    "auto": {
        "read": "auto",
        "edit": "auto",
        "write": "auto",
        "bash": "auto",
        "delete": "ask",
        "external_directory": "auto",
        "network": "auto",
    },
}


def preset_policy(mode: PermissionMode, action: str) -> PermissionPolicy:
    """Policy for ``action`` under ``mode``.

    Unknown actions default to "ask" rather than "auto": an action nobody thought
    about should stop and involve the user, not proceed silently.
    """
    return PERMISSION_PRESETS.get(mode, PERMISSION_PRESETS["safe"]).get(action, "ask")
