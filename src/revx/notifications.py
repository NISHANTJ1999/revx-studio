"""macOS notification support for REVX Studio (Milestone 7).

Uses osascript to send native macOS Notification Center alerts cleanly
without ever crashing callers if Notification Center is unavailable.
"""

from __future__ import annotations

import logging
import os
import subprocess
from typing import Callable, Optional

logger = logging.getLogger("revx.notifications")


def notify(
    title: str,
    message: str,
    subtitle: str = "",
    runner: Optional[Callable[[list[str]], subprocess.CompletedProcess]] = None,
) -> bool:
    """Send a macOS notification via osascript."""
    if os.environ.get("REVX_DISABLE_NOTIFICATIONS") == "1":
        logger.debug("Notification suppressed by REVX_DISABLE_NOTIFICATIONS: %s", message)
        return False

    script_parts = [
        f'display notification "{_escape(message)}"',
        f'with title "{_escape(title)}"',
    ]
    if subtitle:
        script_parts.append(f'subtitle "{_escape(subtitle)}"')

    script = " ".join(script_parts)
    cmd = ["osascript", "-e", script]

    try:
        exec_fn = runner or (
            lambda args: subprocess.run(args, capture_output=True, text=True, timeout=10)
        )
        result = exec_fn(cmd)
        if result.returncode == 0:
            logger.info("Notification sent: %s — %s", title, message)
            return True
        logger.warning("Notification failed: %s", (result.stderr or "").strip())
        return False
    except Exception as exc:
        logger.warning("Could not send notification: %s", exc)
        return False


def notify_job_complete(day_id: str) -> bool:
    """Notify user that daily vlog QC passed and export is ready for review."""
    return notify(
        title="REVX Studio",
        message=f"{day_id} 4K video passed QC and is ready for review.",
        subtitle="Production Complete",
    )


def notify_job_failed(day_id: str, error: str = "") -> bool:
    """Notify user that a stage failed while originals remain safe."""
    msg = f"{day_id} hit an error. Original footage in 02_ORIGINALS is safe."
    if error:
        msg += f" ({error[:90]})"
    return notify(
        title="REVX Studio",
        message=msg,
        subtitle="Production Error",
    )


def notify_qc_failed(day_id: str, failures: list[str]) -> bool:
    """Notify user of technical quality control failure."""
    detail = failures[0][:90] if failures else "Quality gate failed"
    return notify(
        title="REVX Studio",
        message=f"{day_id} QC failed: {detail}",
        subtitle="Quality Control Alert",
    )


def notify_claude_usage_paused(day_id: str) -> bool:
    """Notify user that Claude planning paused at usage limit and can be resumed."""
    return notify(
        title="REVX Studio",
        message=f"{day_id} paused for Claude subscription usage reset. Resume from dashboard.",
        subtitle="Usage Limit Checkpoint",
    )


def notify_ssd_disconnected() -> bool:
    """Notify user that the configured external SSD disconnected cleanly."""
    return notify(
        title="REVX Studio",
        message="External SSD disconnected. Active production paused safely until reconnect.",
        subtitle="Storage Paused",
    )


def _escape(text: str) -> str:
    """Escape special characters for AppleScript double-quoted strings."""
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
