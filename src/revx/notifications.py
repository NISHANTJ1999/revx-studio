"""macOS and Discord notification support for REVX Studio (Milestone 7+).

Sends native macOS Notification Center banners via osascript and optional rich
Discord Webhook embeds so production completion/alerts reach your phone cleanly.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from revx.constants import DISCORD_CONFIG_FILE

logger = logging.getLogger("revx.notifications")

_DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[A-Za-z0-9._-]+$"
)

COLOR_INFO = 0x3498DB
COLOR_SUCCESS = 0x2ECC71
COLOR_WARNING = 0xF39C12
COLOR_ERROR = 0xE74C3C


def validate_discord_webhook_url(webhook_url: str) -> str:
    """Validate and normalize a Discord webhook URL."""
    cleaned = webhook_url.strip()
    if not _DISCORD_WEBHOOK_RE.match(cleaned):
        raise ValueError(
            "Invalid Discord webhook URL. Expected https://discord.com/api/webhooks/<id>/<token>"
        )
    return cleaned


def mask_discord_webhook_url(webhook_url: str) -> str:
    """Return a masked representation so webhook tokens are never exposed in logs or HTML."""
    parts = webhook_url.strip().rstrip("/").split("/")
    if len(parts) < 2:
        return "configured"
    token = parts[-1]
    masked_token = f"{token[:4]}...{token[-4:]}" if len(token) > 10 else "****"
    return "/".join([*parts[:-1], masked_token])


def load_discord_webhook_url(config_path: Optional[Path] = None) -> Optional[str]:
    """Load configured Discord webhook URL from env var override or local config file."""
    env_url = os.environ.get("REVX_DISCORD_WEBHOOK_URL", "").strip()
    if env_url:
        try:
            return validate_discord_webhook_url(env_url)
        except ValueError as exc:
            logger.warning("Ignoring invalid REVX_DISCORD_WEBHOOK_URL: %s", exc)
            return None

    target = config_path or DISCORD_CONFIG_FILE
    if not target.exists():
        return None

    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("enabled", True):
            return None
        url = str(data.get("webhook_url") or "").strip()
        return validate_discord_webhook_url(url) if url else None
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Could not load Discord config (%s): %s", target, exc)
        return None


def save_discord_webhook_url(
    webhook_url: str,
    config_path: Optional[Path] = None,
    enabled: bool = True,
) -> Path:
    """Persist validated Discord webhook config atomically with owner-only permissions."""
    cleaned = validate_discord_webhook_url(webhook_url)
    target = config_path or DISCORD_CONFIG_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    payload = {
        "enabled": enabled,
        "webhook_url": cleaned,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    logger.info("Saved Discord webhook config: %s (%s)", target, mask_discord_webhook_url(cleaned))
    return target


def clear_discord_webhook_url(config_path: Optional[Path] = None) -> bool:
    """Remove local Discord webhook configuration."""
    target = config_path or DISCORD_CONFIG_FILE
    if target.exists():
        target.unlink()
        logger.info("Cleared Discord webhook config: %s", target)
        return True
    return False


def send_discord_notification(
    title: str,
    message: str,
    subtitle: str = "",
    *,
    color: int = COLOR_INFO,
    fields: Optional[dict[str, str]] = None,
    webhook_url: Optional[str] = None,
    config_path: Optional[Path] = None,
    http_post: Optional[Callable[..., Any]] = None,
) -> bool:
    """Send a rich Discord embed via configured webhook URL without failing the caller."""
    if os.environ.get("REVX_DISABLE_NOTIFICATIONS") == "1":
        return False

    target_url = webhook_url or load_discord_webhook_url(config_path=config_path)
    if not target_url:
        return False

    embed: dict[str, Any] = {
        "title": f"{title} — {subtitle}" if subtitle else title,
        "description": message,
        "color": color,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "footer": {"text": "REVX Studio · REVX NOMAD"},
    }
    if fields:
        embed["fields"] = [
            {"name": str(k)[:256], "value": str(v)[:1024], "inline": True}
            for k, v in fields.items()
        ]

    payload = {
        "username": "REVX Studio",
        "content": f"**{subtitle or title}**: {message}",
        "embeds": [embed],
    }

    try:
        post_fn = http_post or httpx.post
        resp = post_fn(target_url, json=payload, timeout=5.0)
        status = getattr(resp, "status_code", 200)
        if 200 <= int(status) < 300:
            logger.info("Discord notification sent: %s — %s", subtitle or title, message)
            return True
        logger.warning("Discord webhook returned HTTP %s", status)
        return False
    except Exception as exc:
        logger.warning("Could not send Discord notification: %s", exc)
        return False


def notify(
    title: str,
    message: str,
    subtitle: str = "",
    runner: Optional[Callable[[list[str]], subprocess.CompletedProcess]] = None,
    *,
    discord_color: int = COLOR_INFO,
    discord_fields: Optional[dict[str, str]] = None,
    webhook_url: Optional[str] = None,
    config_path: Optional[Path] = None,
    http_post: Optional[Callable[..., Any]] = None,
) -> bool:
    """Send notifications via macOS osascript and configured Discord webhook."""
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

    os_ok = False
    try:
        exec_fn = runner or (
            lambda args: subprocess.run(args, capture_output=True, text=True, timeout=10)
        )
        result = exec_fn(cmd)
        if result.returncode == 0:
            logger.info("Notification sent: %s — %s", title, message)
            os_ok = True
        else:
            logger.warning("Notification failed: %s", (result.stderr or "").strip())
    except Exception as exc:
        logger.warning("Could not send notification: %s", exc)

    discord_ok = send_discord_notification(
        title=title,
        message=message,
        subtitle=subtitle,
        color=discord_color,
        fields=discord_fields,
        webhook_url=webhook_url,
        config_path=config_path,
        http_post=http_post,
    )
    return os_ok or discord_ok


def notify_job_complete(day_id: str, summary: Optional[dict[str, Any]] = None) -> bool:
    """Notify user that daily vlog QC passed and export is ready for review."""
    fields: dict[str, str] = {}
    if summary:
        if summary.get("resolution"):
            fields["Spec"] = f"{summary['resolution']} @ {summary.get('fps', 30)}fps"
        if summary.get("duration") is not None:
            fields["Duration"] = f"{float(summary['duration']):.1f}s"
        if summary.get("lufs") is not None:
            fields["Loudness"] = f"{float(summary['lufs']):.1f} LUFS"
        if summary.get("export_path"):
            fields["Export Path"] = str(summary["export_path"])

    return notify(
        title="REVX Studio",
        message=f"{day_id} 4K video passed QC and is ready for review.",
        subtitle="Production Complete",
        discord_color=COLOR_SUCCESS,
        discord_fields=fields or None,
    )


def notify_job_failed(day_id: str, error: str = "") -> bool:
    """Notify user that a stage failed while originals remain safe."""
    msg = f"{day_id} hit an error. Original footage in 02_ORIGINALS is safe."
    if error:
        msg += f" ({error[:120]})"
    return notify(
        title="REVX Studio",
        message=msg,
        subtitle="Production Error",
        discord_color=COLOR_ERROR,
        discord_fields={"Originals": "Untouched in 02_ORIGINALS"},
    )


def notify_qc_failed(day_id: str, failures: list[str]) -> bool:
    """Notify user of technical quality control failure."""
    detail = failures[0][:120] if failures else "Quality gate failed"
    return notify(
        title="REVX Studio",
        message=f"{day_id} QC failed: {detail}",
        subtitle="Quality Control Alert",
        discord_color=COLOR_ERROR,
        discord_fields={"Checks Failed": "; ".join(failures[:3]) or "Unknown"},
    )


def notify_claude_usage_paused(day_id: str) -> bool:
    """Notify user that Claude planning paused at usage limit and can be resumed."""
    return notify(
        title="REVX Studio",
        message=f"{day_id} paused for Claude subscription usage reset. Resume from dashboard.",
        subtitle="Usage Limit Checkpoint",
        discord_color=COLOR_WARNING,
        discord_fields={"Next Action": "Resume via http://127.0.0.1:8765 or `revx resume`"},
    )


def notify_ssd_disconnected() -> bool:
    """Notify user that the configured external SSD disconnected cleanly."""
    return notify(
        title="REVX Studio",
        message="External SSD disconnected. Active production paused safely until reconnect.",
        subtitle="Storage Paused",
        discord_color=COLOR_WARNING,
        discord_fields={"Recovery": "Reconnect SSD to auto-resume"},
    )


def _escape(text: str) -> str:
    """Escape special characters for AppleScript double-quoted strings."""
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
