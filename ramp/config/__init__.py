"""Layered configuration, profiles and permission presets (ARCH.md §8)."""

from ramp.config.loader import default_home, find_project_config, load_config
from ramp.config.preset import PERMISSION_PRESETS, preset_policy
from ramp.config.profile import ProfilePaths, ensure_profile, list_profiles, profile_paths
from ramp.config.schema import (
    AgentConfig,
    Config,
    DiscoveryConfig,
    ModelConfig,
    PermissionConfig,
    ProviderConfig,
)

__all__ = [
    "PERMISSION_PRESETS",
    "AgentConfig",
    "Config",
    "DiscoveryConfig",
    "ModelConfig",
    "PermissionConfig",
    "ProfilePaths",
    "ProviderConfig",
    "default_home",
    "ensure_profile",
    "find_project_config",
    "list_profiles",
    "load_config",
    "preset_policy",
    "profile_paths",
]
