"""Milestone 1 production coordinator for REVX Studio.

Binds SSDManager, RevxDatabase, and FootageWatcher together so incoming footage
automatically creates or attaches to the daily production job, enforces SSD
verification and storage thresholds, and handles daily creative note submission.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from revx.constants import (
    DEFAULT_STABILITY_CHECK_INTERVAL,
    DEFAULT_STABILITY_SECONDS,
    JobState,
)
from revx.models import IncomingFile, SSDStatus
from revx.storage.database import RevxDatabase
from revx.storage.file_watcher import FootageWatcher
from revx.storage.ssd_manager import SSDManager

logger = logging.getLogger("revx.service")


class StudioService:
    """Coordinates SSD verification, footage watching, and daily job creation."""

    def __init__(
        self,
        db: RevxDatabase,
        ssd_manager: SSDManager,
        stability_seconds: float = DEFAULT_STABILITY_SECONDS,
        stability_check_interval: float = DEFAULT_STABILITY_CHECK_INTERVAL,
        ssd_poll_interval: float = 5.0,
        on_note_submitted: Optional[Callable[[str, str], None]] = None,
    ):
        self.db = db
        self.ssd = ssd_manager
        self.stability_seconds = stability_seconds
        self.stability_check_interval = stability_check_interval
        self.ssd_poll_interval = ssd_poll_interval
        self._on_note_submitted = on_note_submitted

        self._lock = threading.RLock()
        self._watcher: Optional[FootageWatcher] = None
        self._monitor_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._last_ssd_connected: Optional[bool] = None

    def start(self) -> None:
        """Start SSD monitoring and footage watching if SSD is connected."""
        self._stop_event.clear()
        self._try_start_watcher()

        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            daemon=True,
            name="revx-ssd-monitor",
        )
        self._monitor_thread.start()

    def stop(self) -> None:
        """Stop SSD monitoring and footage watching cleanly."""
        self._stop_event.set()
        self._stop_watcher()
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=5)

    def _try_start_watcher(self) -> bool:
        """Attempt to verify SSD and start watching 01_INCOMING."""
        with self._lock:
            if not self.ssd.is_configured:
                return False

            status, _ = self.ssd.get_status()
            if status != SSDStatus.CONNECTED or not self.ssd.incoming_dir:
                return False

            if self._watcher is not None:
                return True

            self._watcher = FootageWatcher(
                incoming_dir=self.ssd.incoming_dir,
                on_file_ready=self.handle_incoming_file,
                stability_seconds=self.stability_seconds,
                check_interval=self.stability_check_interval,
            )
            self._watcher.start()
            existing_count = self._watcher.scan_and_process_existing()
            logger.info("Footage watcher active (%d existing files queued)", existing_count)
            self._last_ssd_connected = True
            return True

    def _stop_watcher(self) -> None:
        with self._lock:
            if self._watcher is not None:
                self._watcher.stop()
                self._watcher = None

    def _monitor_loop(self) -> None:
        """Background monitor for SSD mount/disconnect events."""
        while not self._stop_event.wait(self.ssd_poll_interval):
            try:
                if not self.ssd.is_configured:
                    continue

                status, _ = self.ssd.get_status()
                is_connected = status == SSDStatus.CONNECTED

                if is_connected and self._watcher is None:
                    logger.info("External SSD connected; resuming watcher")
                    self._resume_paused_jobs()
                    self._try_start_watcher()
                elif not is_connected and self._last_ssd_connected is not False:
                    logger.warning("External SSD disconnected; pausing active watcher")
                    self._stop_watcher()
                    self._pause_active_job_for_disconnect()
                    self._last_ssd_connected = False
            except Exception:
                logger.exception("Error in SSD monitor loop")

    def _pause_active_job_for_disconnect(self) -> None:
        with self._lock:
            active = self.db.get_active_job()
            if active and active["state"] in JobState.OPEN_FOR_FOOTAGE_STATES | JobState.FROZEN_STATES:
                self.db.set_state(f"paused_prev_state_{active['day_id']}", active["state"])
                self.db.update_job_state(
                    active["day_id"],
                    JobState.PAUSED_SSD_DISCONNECTED,
                    "External SSD disconnected.",
                )

    def _resume_paused_jobs(self) -> None:
        with self._lock:
            for job in self.db.get_paused_ssd_jobs():
                day_id = job["day_id"]
                prev_state = self.db.get_state(
                    f"paused_prev_state_{day_id}",
                    default=JobState.WAITING_FOR_DAILY_NOTE,
                )
                self.db.update_job_state(day_id, prev_state, None)
                logger.info("Resumed %s → %s after SSD reconnect", day_id, prev_state)

    def handle_incoming_file(self, incoming: IncomingFile) -> Optional[str]:
        """Handle a newly detected and stable file in 01_INCOMING.

        Returns:
            The day_id the file was assigned to, or None if flagged for recovery
            or blocked (e.g. SSD disconnected / insufficient space).
        """
        with self._lock:
            try:
                self.ssd.verify_ssd()
            except RuntimeError as exc:
                logger.warning("Cannot process %s — SSD check failed: %s", incoming.filename, exc)
                return None

            has_space, space_msg = self.ssd.has_sufficient_space()
            if not has_space:
                logger.error("Storage critical while processing %s: %s", incoming.filename, space_msg)
                active = self.db.get_active_job()
                if active:
                    self.db.update_job_state(
                        active["day_id"],
                        JobState.NEEDS_ATTENTION,
                        space_msg,
                    )
                return None

            active_job = self.db.get_active_job()

            # If a job is already frozen (post-brief production in flight),
            # never silently mix late files or start another day prematurely.
            if active_job and active_job["state"] in JobState.FROZEN_STATES:
                self.db.register_incoming_file(
                    day_id=None,
                    filename=incoming.filename,
                    filepath=str(incoming.filepath),
                    size_bytes=incoming.size_bytes,
                    status="RECOVERY_FLAGGED",
                    sha256=incoming.sha256,
                )
                logger.warning(
                    "Late footage %s arrived while %s is in %s; flagged for controlled recovery",
                    incoming.filename,
                    active_job["day_id"],
                    active_job["state"],
                )
                return None

            if active_job and active_job["state"] in JobState.OPEN_FOR_FOOTAGE_STATES:
                day_id = active_job["day_id"]
            else:
                day_id = self.db.create_job()
                export_dir = self.ssd.ensure_day_export_dirs(day_id)
                self.db.set_export_path(day_id, str(export_dir))

            self.db.register_incoming_file(
                day_id=day_id,
                filename=incoming.filename,
                filepath=str(incoming.filepath),
                size_bytes=incoming.size_bytes,
                status="DETECTED",
                sha256=incoming.sha256,
            )

            tracked = self.db.get_incoming_files(day_id=day_id)
            job = self.db.get_job(day_id)
            if job:
                self.db.update_job_clips(day_id, len(tracked), job.get("total_duration", 0.0))
                if job["state"] == JobState.FOOTAGE_DETECTED:
                    self.db.update_job_state(day_id, JobState.WAITING_FOR_DAILY_NOTE)

            return day_id

    def submit_daily_note(
        self,
        day_id: str,
        note_text: str,
        voice_note_path: Optional[str] = None,
    ) -> dict:
        """Persist the daily creative brief for an open job."""
        with self._lock:
            job = self.db.get_job(day_id)
            if not job:
                raise ValueError(f"Job not found: {day_id}")

            self.db.set_creative_note(day_id, note_text, voice_note_path=voice_note_path)
            logger.info("Daily note saved for %s", day_id)

            if self._on_note_submitted:
                self._on_note_submitted(day_id, note_text)

            updated = self.db.get_job(day_id)
            assert updated is not None
            return updated
