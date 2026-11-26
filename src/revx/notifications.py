"""macOS notification support for REVX Studio.

Uses osascript to send native macOS notifications.
"""

from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger("revx.notifications")


def notify(title: str, message: str, subtitle: str = "") -> bool:
    """Send a macOS notification via osascript.

    Args:
        title: Notification title.
        message: Notification body text.
        subtitle: Optional subtitle.

    Returns:
        True if the notification was sent successfully.
    """
    script_parts = [
        f'display notification "{_escape(message)}"',
        f'with title "{_escape(title)}"',
    ]
    if subtitle:
        script_parts.append(f'subtitle "{_escape(subtitle)}"')

    script = " ".join(script_parts)

    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            logger.info("Notification sent: %s — %s", title, message)
            return True
        else:
            logger.warning("Notification failed: %s", result.stderr.strip())
            return False
    except Exception as exc:
        logger.warning("Could not send notification: %s", exc)
        return False


def notify_job_complete(day_id: str) -> bool:
    """Send a notification that a production job is ready for review."""
    return notify(
        title="REVX Studio",
        message=f"{day_id} video is ready for review.",
        subtitle="Production Complete",
    )


def notify_job_failed(day_id: str, error: str = "") -> bool:
    """Send a notification that a production job failed."""
    msg = f"{day_id} encountered an error. Original footage is safe."
    if error:
        msg += f" ({error[:80]})"
    return notify(
        title="REVX Studio",
        message=msg,
        subtitle="Production Error",
    )


def _escape(text: str) -> str:
    """Escape special characters for AppleScript strings."""
    return text.replace("\\", "\\\\").replace('"', '\\"')
