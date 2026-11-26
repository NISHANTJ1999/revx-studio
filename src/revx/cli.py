"""REVX Studio CLI entry point.

Provides single commands for starting, stopping, checking status,
configuring storage, and running system diagnostics.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import uvicorn

from revx.api.dashboard import create_app
from revx.constants import (
    DASHBOARD_HOST,
    DASHBOARD_PORT,
    DATABASE_DIR,
    DB_FILENAME,
    INTERNAL_DIRS,
    PID_FILE,
)
from revx.launchd import install_launch_agent, uninstall_launch_agent
from revx.logging_config import setup_logging
from revx.notifications import (
    clear_discord_webhook_url,
    load_discord_webhook_url,
    mask_discord_webhook_url,
    notify,
    save_discord_webhook_url,
)
from revx.service import StudioService
from revx.storage.database import RevxDatabase
from revx.storage.ssd_manager import SSDManager


def main() -> None:
    """Main entry point for REVX Studio."""
    parser = argparse.ArgumentParser(
        prog="revx",
        description="REVX Studio — Autonomous AI Motorcycle Vlogging Production System",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # start
    start_parser = subparsers.add_parser("start", help="Start REVX Studio")
    start_parser.add_argument(
        "--port", type=int, default=DASHBOARD_PORT, help="Dashboard port"
    )
    start_parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )

    # stop
    subparsers.add_parser("stop", help="Stop a running REVX Studio instance")

    # status
    subparsers.add_parser("status", help="Show current production and SSD status")

    # setup-ssd
    ssd_parser = subparsers.add_parser("setup-ssd", help="Configure the external SSD")
    ssd_parser.add_argument("volume_path", help="Path to mounted external SSD volume")

    # setup-archive
    archive_parser = subparsers.add_parser(
        "setup-archive", help="Configure an external long-term archive drive"
    )
    archive_parser.add_argument(
        "volume_path", help="Path to mounted external archive volume"
    )

    # diag
    subparsers.add_parser("diag", help="Run full system diagnostics")

    # resume
    resume_parser = subparsers.add_parser("resume", help="Resume an interrupted day from checkpoint")
    resume_parser.add_argument("day_id", help="Day identifier (e.g. DAY_001)")

    # install-service / uninstall-service (launchd)
    inst_parser = subparsers.add_parser(
        "install-service", help="Install macOS launchd background service"
    )
    inst_parser.add_argument(
        "--load", action="store_true", help="Bootstrap the LaunchAgent immediately via launchctl"
    )
    uninst_parser = subparsers.add_parser(
        "uninstall-service", help="Remove macOS launchd background service"
    )
    uninst_parser.add_argument(
        "--unload", action="store_true", help="Unload the LaunchAgent via launchctl before removal"
    )

    # setup-discord / test-discord
    discord_parser = subparsers.add_parser(
        "setup-discord", help="Configure a Discord webhook URL for mobile/desktop notifications"
    )
    discord_parser.add_argument(
        "webhook_url",
        nargs="?",
        help="Discord webhook URL (https://discord.com/api/webhooks/...)",
    )
    discord_parser.add_argument(
        "--clear", action="store_true", help="Remove configured Discord webhook"
    )
    discord_parser.add_argument(
        "--test", action="store_true", help="Send a test alert after saving"
    )
    subparsers.add_parser("test-discord", help="Send a test notification to macOS & Discord")

    args = parser.parse_args()

    if args.command == "start":
        _cmd_start(args)
    elif args.command == "stop":
        _cmd_stop()
    elif args.command == "status":
        _cmd_status()
    elif args.command == "setup-ssd":
        _cmd_setup_ssd(args)
    elif args.command == "setup-archive":
        _cmd_setup_archive(args)
    elif args.command == "diag":
        _cmd_diag()
    elif args.command == "resume":
        _cmd_resume(args)
    elif args.command == "install-service":
        _cmd_install_service(args)
    elif args.command == "uninstall-service":
        _cmd_uninstall_service(args)
    elif args.command == "setup-discord":
        _cmd_setup_discord(args)
    elif args.command == "test-discord":
        _cmd_test_discord()
    else:
        parser.print_help()


def _read_running_pid() -> int | None:
    """Return PID from PID_FILE if that process is alive, else clean up and return None."""
    if not PID_FILE.exists():
        return None
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
        return pid
    except (ValueError, ProcessLookupError, PermissionError, OSError):
        PID_FILE.unlink(missing_ok=True)
        return None


def _cmd_start(args) -> None:
    """Start the REVX Studio dashboard, SSD monitor, and incoming file watcher."""
    existing_pid = _read_running_pid()
    if existing_pid:
        print(f"REVX Studio is already running (PID {existing_pid}).")
        print(f"Dashboard: http://{DASHBOARD_HOST}:{args.port}")
        sys.exit(1)

    logger = setup_logging(level=args.log_level)
    logger.info("Starting REVX Studio v0.1.0")

    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    db = RevxDatabase()
    db.connect()
    ssd = SSDManager()

    service = StudioService(db=db, ssd_manager=ssd)
    service.start()

    def on_note_submitted(day_id: str, note_text: str) -> None:
        logger.info("Daily brief recorded for %s (%d chars)", day_id, len(note_text))

    app = create_app(
        db=db,
        ssd_manager=ssd,
        on_note_submitted=on_note_submitted,
        service=service,
    )

    cleaned_up = False

    def cleanup() -> None:
        nonlocal cleaned_up
        if cleaned_up:
            return
        cleaned_up = True
        logger.info("Shutting down REVX Studio...")
        service.stop()
        db.close()
        PID_FILE.unlink(missing_ok=True)

    def handle_signal(signum, frame) -> None:
        cleanup()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    logger.info("Dashboard listening on http://%s:%d", DASHBOARD_HOST, args.port)
    try:
        uvicorn.run(app, host=DASHBOARD_HOST, port=args.port, log_level="warning")
    finally:
        cleanup()


def _cmd_stop() -> None:
    """Stop a running REVX Studio process gracefully."""
    pid = _read_running_pid()
    if not pid:
        print("REVX Studio is not running.")
        return

    print(f"Stopping REVX Studio (PID {pid})...")
    os.kill(pid, signal.SIGTERM)

    for _ in range(50):
        try:
            os.kill(pid, 0)
            time.sleep(0.1)
        except ProcessLookupError:
            PID_FILE.unlink(missing_ok=True)
            print("REVX Studio stopped.")
            return

    print("Process did not exit in time; sending SIGKILL...")
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
    PID_FILE.unlink(missing_ok=True)
    print("REVX Studio stopped.")


def _cmd_status() -> None:
    """Show current REVX Studio status."""
    setup_logging(level="WARNING", log_to_file=False)
    db = RevxDatabase()
    db.connect()
    ssd = SSDManager()

    print("=== REVX Studio Status ===\n")

    pid = _read_running_pid()
    print(f"  Service: {'Running (PID ' + str(pid) + ')' if pid else 'Stopped'}")

    _status, info = ssd.get_status()
    if info:
        print(f"  SSD: Connected — {info.volume_name} ({info.free_gb:.1f} GB free / {info.total_gb:.1f} GB)")
    elif ssd.is_configured:
        print("  SSD: Disconnected")
    else:
        print("  SSD: Not configured")

    _arch_status, arch_info = ssd.get_archive_status()
    if arch_info:
        print(f"  Archive Drive: Connected — {arch_info.volume_name} ({arch_info.free_gb:.1f} GB free)")

    job = db.get_latest_job()
    if job:
        print(f"  Latest Job: {job['day_id']} [{job['state']}]")
        print(f"  Tracked Clips: {job['clip_count']} | Duration: {job['total_duration']:.0f}s")
    else:
        print("  No production jobs yet.")

    active = db.get_active_job()
    if active:
        print(f"  Active Job: {active['day_id']} [{active['state']}]")

    recovery = db.get_recovery_files()
    if recovery:
        print(f"  Recovery Queue: {len(recovery)} late file(s) flagged")

    discord_url = load_discord_webhook_url()
    print(
        f"  Discord Alerts: {'Configured (' + mask_discord_webhook_url(discord_url) + ')' if discord_url else 'Not configured'}"
    )

    db.close()
    print()


def _cmd_setup_ssd(args) -> None:
    """Configure the external SSD."""
    setup_logging(log_to_file=False)
    ssd = SSDManager()

    try:
        info = ssd.setup_ssd(args.volume_path)
        print(f"\nSSD configured: {info.volume_name}")
        print(f"  Path: {info.volume_path}")
        print(f"  Free: {info.free_gb:.1f} GB / {info.total_gb:.1f} GB")
        print(f"  Volume UUID: {info.volume_uuid or 'N/A'}")
        print(f"  REVX ID: {info.revx_volume_id}")
        print(f"  Root: {info.volume_path / 'REVX_STUDIO'}")
    except Exception as exc:
        print(f"\nSetup failed: {exc}")
        sys.exit(1)


def _cmd_setup_archive(args) -> None:
    """Configure the optional long-term archive drive."""
    setup_logging(log_to_file=False)
    ssd = SSDManager()

    try:
        info = ssd.setup_archive_drive(args.volume_path)
        print(f"\nArchive drive configured: {info.volume_name}")
        print(f"  Path: {info.volume_path}")
        print(f"  Free: {info.free_gb:.1f} GB / {info.total_gb:.1f} GB")
    except Exception as exc:
        print(f"\nArchive setup failed: {exc}")
        sys.exit(1)


def _cmd_diag() -> None:
    """Run system diagnostics."""
    setup_logging(level="WARNING", log_to_file=False)

    print("=== REVX Studio Diagnostics ===\n")
    print(f"  Python: {sys.version.split()[0]} ({sys.executable})")

    # FFmpeg / FFprobe / VideoToolbox
    ffmpeg_path = shutil.which("ffmpeg")
    print(f"  FFmpeg: {ffmpeg_path or 'MISSING'}")
    ffprobe_path = shutil.which("ffprobe")
    print(f"  FFprobe: {ffprobe_path or 'MISSING'}")

    if ffmpeg_path:
        enc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        has_vt = "h264_videotoolbox" in enc.stdout
        print(f"  VideoToolbox (h264_videotoolbox): {'Available' if has_vt else 'Not available'}")

    # Claude CLI
    claude_path = shutil.which("claude")
    if claude_path:
        ver = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=10
        )
        print(f"  Claude CLI: {claude_path} ({ver.stdout.strip()})")
    else:
        print("  Claude CLI: MISSING")

    # Internal dirs & Database
    for d in INTERNAL_DIRS:
        print(f"  Dir {d.name}: {'OK' if d.exists() else 'Missing'} ({d})")

    db_path = DATABASE_DIR / DB_FILENAME
    if db_path.exists():
        db = RevxDatabase(db_path=db_path)
        db.connect()
        ok = db.check_integrity()
        db.close()
        print(f"  Database: {'OK' if ok else 'INTEGRITY ERROR'} ({db_path})")
    else:
        print(f"  Database: Not initialized yet ({db_path})")

    # SSD
    ssd = SSDManager()
    _status, info = ssd.get_status()
    if info:
        storage = ssd.check_storage()
        print(
            f"  SSD: Connected — {info.volume_name} "
            f"({storage['free_gb']:.1f} GB free, status={storage['status']})"
        )
    elif ssd.is_configured:
        print("  SSD: Configured but DISCONNECTED")
    else:
        print("  SSD: Not configured")

    # Service PID & launchd
    pid = _read_running_pid()
    print(f"  Running Process: {'PID ' + str(pid) if pid else 'None'}")

    plist = Path.home() / "Library" / "LaunchAgents" / "com.revx.studio.plist"
    print(f"  LaunchAgent: {'Installed' if plist.exists() else 'Not installed'} ({plist})")
    discord_url = load_discord_webhook_url()
    print(
        f"  Discord Webhook: {mask_discord_webhook_url(discord_url) if discord_url else 'Not configured'}"
    )
    print()


def _cmd_resume(args) -> None:
    """Resume a paused or failed production job from its saved stage checkpoint."""
    setup_logging(log_to_file=True)
    db = RevxDatabase()
    db.connect()
    ssd = SSDManager()
    service = StudioService(db=db, ssd_manager=ssd)
    try:
        updated = service.resume_day(args.day_id, force=True)
        print(f"Resumed {args.day_id} -> state: {updated['state']}")
    except Exception as exc:
        print(f"Resume failed for {args.day_id}: {exc}")
        sys.exit(1)
    finally:
        db.close()


def _cmd_install_service(args) -> None:
    """Install com.revx.studio macOS LaunchAgent plist."""
    setup_logging(log_to_file=False)
    try:
        plist = install_launch_agent(load_now=bool(args.load))
        print(f"LaunchAgent installed: {plist}")
        if not args.load:
            print("Run `launchctl bootstrap gui/$(id -u) " + str(plist) + "` or pass --load to start immediately.")
    except Exception as exc:
        print(f"LaunchAgent install failed: {exc}")
        sys.exit(1)


def _cmd_uninstall_service(args) -> None:
    """Remove com.revx.studio macOS LaunchAgent plist."""
    setup_logging(log_to_file=False)
    removed = uninstall_launch_agent(unload_now=bool(args.unload))
    print("LaunchAgent removed." if removed else "LaunchAgent was not installed.")


def _cmd_setup_discord(args) -> None:
    """Configure or clear the Discord webhook URL."""
    setup_logging(log_to_file=False)
    if args.clear:
        cleared = clear_discord_webhook_url()
        print("Discord webhook removed." if cleared else "No Discord webhook was configured.")
        return

    if not args.webhook_url:
        print("Provide a Discord webhook URL or pass --clear.")
        sys.exit(1)

    try:
        saved = save_discord_webhook_url(args.webhook_url)
        print(f"Discord webhook saved ({mask_discord_webhook_url(args.webhook_url)}) -> {saved}")
        if args.test:
            _cmd_test_discord()
    except ValueError as exc:
        print(f"Discord setup failed: {exc}")
        sys.exit(1)


def _cmd_test_discord() -> None:
    """Send a test notification to configured Discord webhook and macOS."""
    setup_logging(log_to_file=False)
    url = load_discord_webhook_url()
    if not url:
        print("Discord webhook is not configured. Run: revx setup-discord <WEBHOOK_URL>")
        sys.exit(1)
    ok = notify(
        title="REVX Studio",
        message="Discord mobile & desktop alerts are active.",
        subtitle="Test Alert",
        discord_fields={"Channel": mask_discord_webhook_url(url)},
    )
    if ok:
        print(f"Test notification sent cleanly ({mask_discord_webhook_url(url)}).")
    else:
        print("Notification failed to send; check logs and network.")
        sys.exit(1)


if __name__ == "__main__":
    main()
