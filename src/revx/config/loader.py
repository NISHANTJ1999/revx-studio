"""Permanent YAML editorial configuration loader for REVX Studio."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import yaml

from revx.constants import CONFIG_DIR, REPO_CONFIG_DIR

CONFIG_FILENAMES = (
    "channel_identity.yaml",
    "camera_profile.yaml",
    "editing_rules.yaml",
    "audio_rules.yaml",
    "color_profile.yaml",
    "export_profile.yaml",
)


def load_yaml_config(filename: str, user_config_dir: Optional[Path] = None) -> dict[str, Any]:
    """Load a permanent configuration YAML, preferring user override if present."""
    override_dir = user_config_dir or CONFIG_DIR
    override_path = override_dir / filename
    default_path = REPO_CONFIG_DIR / filename

    target = override_path if override_path.exists() else default_path
    if not target.exists():
        return {}
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def load_all_editorial_configs(user_config_dir: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """Load all permanent REVX NOMAD editorial configuration files."""
    return {
        Path(name).stem: load_yaml_config(name, user_config_dir=user_config_dir)
        for name in CONFIG_FILENAMES
    }
