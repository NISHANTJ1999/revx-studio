"""macOS launchd LaunchAgent generation and management for REVX Studio (Milestone 7)."""

from __future__ import annotations

import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Optional

from revx.constants import LOG_DIR

logger = logging.getLogger("revx.launchd")

LAUNCHD_LABEL = "com.revx.studio"
DEFAULT_LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_TEMPLATE_PATH = REPO_ROOT / "scripts" / "com.revx.studio.plist.template"


def render_launchd_plist(
    repo_dir: Optional[Path] = None,
    python_bin: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    template_path: Optional[Path] = None,
) -> str:
    """Render the com.revx.studio LaunchAgent XML plist from template and validate it."""
    tpl = template_path or DEFAULT_TEMPLATE_PATH
    if not tpl.exists():
        raise FileNotFoundError(f"LaunchAgent template not found: {tpl}")

    resolved_repo = (repo_dir or REPO_ROOT).resolve()
    resolved_python = (python_bin or Path(sys.executable)).resolve()
    resolved_home = (home_dir or Path.home()).resolve()

    raw = tpl.read_text(encoding="utf-8")
    rendered = (
        raw.replace("__VENV_PYTHON__", str(resolved_python))
        .replace("__REPO_PATH__", str(resolved_repo))
        .replace("__HOME__", str(resolved_home))
    )

    # Validate strict XML property list syntax before writing anywhere
    parsed = plistlib.loads(rendered.encode("utf-8"))
    if parsed.get("Label") != LAUNCHD_LABEL:
        raise ValueError(f"Invalid plist Label: {parsed.get('Label')}")
    return rendered


def install_launch_agent(
    repo_dir: Optional[Path] = None,
    python_bin: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    launch_agents_dir: Optional[Path] = None,
    template_path: Optional[Path] = None,
    load_now: bool = False,
) -> Path:
    """Write ~/Library/LaunchAgents/com.revx.studio.plist and optionally bootstrap it."""
    target_dir = launch_agents_dir or DEFAULT_LAUNCH_AGENTS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    log_dir = (
        (home_dir / "Library" / "Application Support" / "REVXStudio" / "logs")
        if home_dir is not None
        else LOG_DIR
    )
    log_dir.mkdir(parents=True, exist_ok=True)

    rendered = render_launchd_plist(
        repo_dir=repo_dir,
        python_bin=python_bin,
        home_dir=home_dir,
        template_path=template_path,
    )

    plist_path = target_dir / f"{LAUNCHD_LABEL}.plist"
    tmp_path = plist_path.with_suffix(".plist.tmp")
    tmp_path.write_text(rendered, encoding="utf-8")
    os.replace(tmp_path, plist_path)
    logger.info("Installed LaunchAgent plist: %s", plist_path)

    if load_now:
        uid = os.getuid()
        domain = f"gui/{uid}"
        subprocess.run(
            ["launchctl", "bootout", domain, str(plist_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        res = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap failed: {res.stderr.strip()}")
        logger.info("Bootstrapped launchd service %s in %s", LAUNCHD_LABEL, domain)

    return plist_path


def uninstall_launch_agent(
    launch_agents_dir: Optional[Path] = None,
    unload_now: bool = False,
) -> bool:
    """Remove LaunchAgent plist and optionally unload the running launchd job."""
    target_dir = launch_agents_dir or DEFAULT_LAUNCH_AGENTS_DIR
    plist_path = target_dir / f"{LAUNCHD_LABEL}.plist"

    if unload_now and plist_path.exists():
        uid = os.getuid()
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}", str(plist_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )

    if plist_path.exists():
        plist_path.unlink()
        logger.info("Removed LaunchAgent plist: %s", plist_path)
        return True
    return False
