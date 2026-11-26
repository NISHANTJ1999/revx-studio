"""Production coordinator for REVX Studio (Milestones 1 & 2).

Binds SSDManager, RevxDatabase, FootageWatcher, and IngestionPipeline together:
  - Watches 01_INCOMING and detects stable footage into daily jobs.
  - Prevents previously ingested files in 01_INCOMING from re-triggering new days.
  - Freezes a day's footage upon daily creative brief submission and executes
    automated ingestion + immutable source_manifest.json generation.
  - Flags late-arriving clips for controlled recovery and lets the user assign or
    dismiss them cleanly.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable, Optional

from revx.agent.claude_editor import ClaudeEditor, ClaudeUsageLimitError
from revx.constants import (
    DEFAULT_STABILITY_CHECK_INTERVAL,
    DEFAULT_STABILITY_SECONDS,
    MAX_STAGE_RETRIES,
    JobState,
)
from revx.editor.ffmpeg_engine import FFmpegEngine, RenderResult
from revx.ingestion import IngestionError, IngestionPipeline
from revx.media.analyzer import AnalysisError, MediaAnalyzer
from revx.media.transcriber import Transcriber
from revx.models import AnalysisSummary, EditPlan, IncomingFile, SourceClip, SSDStatus
from revx.notifications import (
    notify_claude_usage_paused,
    notify_job_complete,
    notify_job_failed,
    notify_qc_failed,
    notify_ssd_disconnected,
)
from revx.quality_control import (
    QualityControlError,
    QualityControlReport,
    QualityControlValidator,
)
from revx.storage.database import RevxDatabase
from revx.storage.file_watcher import FootageWatcher
from revx.storage.ssd_manager import SSDManager

logger = logging.getLogger("revx.service")


class StudioService:
    """Coordinates SSD verification, footage watching, ingestion, and recovery."""

    def __init__(
        self,
        db: RevxDatabase,
        ssd_manager: SSDManager,
        stability_seconds: float = DEFAULT_STABILITY_SECONDS,
        stability_check_interval: float = DEFAULT_STABILITY_CHECK_INTERVAL,
        ssd_poll_interval: float = 5.0,
        on_note_submitted: Optional[Callable[[str, str], None]] = None,
        auto_analyze: bool = True,
        transcriber: Optional[Transcriber] = None,
        generate_proxies: bool = True,
        auto_plan: bool = True,
        claude_editor: Optional[ClaudeEditor] = None,
        auto_render: bool = True,
        ffmpeg_engine: Optional[FFmpegEngine] = None,
        auto_qc: bool = True,
        qc_validator: Optional[QualityControlValidator] = None,
        notifications_enabled: bool = True,
    ):
        self.db = db
        self.ssd = ssd_manager
        self.stability_seconds = stability_seconds
        self.stability_check_interval = stability_check_interval
        self.ssd_poll_interval = ssd_poll_interval
        self._on_note_submitted = on_note_submitted
        self.auto_analyze = auto_analyze
        self._transcriber = transcriber
        self._generate_proxies = generate_proxies
        self.auto_plan = auto_plan
        self._claude_editor = claude_editor
        self.auto_render = auto_render
        self._ffmpeg_engine = ffmpeg_engine
        self.auto_qc = auto_qc
        self._qc_validator = qc_validator
        self.notifications_enabled = notifications_enabled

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
        """Verify SSD and start watching 01_INCOMING."""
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
            logger.info("Footage watcher active (%d existing files scanned)", existing_count)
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

    def _notify(self, fn: Callable, *args) -> None:
        if self.notifications_enabled:
            try:
                fn(*args)
            except Exception:
                logger.warning("Notification helper %s raised unexpectedly", getattr(fn, "__name__", fn))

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
                self._notify(notify_ssd_disconnected)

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
        """Handle a stable video file detected in 01_INCOMING.

        Returns:
            The day_id the file was assigned to, or None if already handled,
            flagged for recovery, or blocked by SSD/storage checks.
        """
        with self._lock:
            try:
                self.ssd.verify_ssd()
            except RuntimeError as exc:
                logger.warning("Cannot process %s — SSD check failed: %s", incoming.filename, exc)
                return None

            # Ignore files already tracked/ingested from prior days (never deleted from 01_INCOMING)
            if self.db.is_filepath_already_handled(str(incoming.filepath), incoming.size_bytes):
                logger.debug("Skipping already-handled incoming file: %s", incoming.filename)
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

            # Late footage arriving while a job is frozen must be isolated for recovery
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
        run_async: bool = False,
        auto_ingest: bool = True,
    ) -> dict:
        """Save daily creative brief, freeze the batch, and trigger automated ingestion."""
        with self._lock:
            job = self.db.get_job(day_id)
            if not job:
                raise ValueError(f"Job not found: {day_id}")

            self.db.set_creative_note(day_id, note_text, voice_note_path=voice_note_path)
            logger.info("Daily note saved for %s", day_id)

            if self._on_note_submitted:
                self._on_note_submitted(day_id, note_text)

            if auto_ingest:
                self.db.update_job_state(day_id, JobState.INGESTING)
                if run_async:
                    thread = threading.Thread(
                        target=self._run_ingestion_safe,
                        args=(day_id,),
                        daemon=True,
                        name=f"ingest-{day_id}",
                    )
                    thread.start()
                else:
                    self.run_ingestion(day_id)
                    if self.auto_analyze:
                        self.run_analysis(day_id)
                        if self.auto_plan:
                            self.run_planning(day_id)
                            if self.auto_render:
                                self.run_rendering(day_id)
                                if self.auto_qc:
                                    self.run_qc(day_id)

            updated = self.db.get_job(day_id)
            assert updated is not None
            return updated

    def _run_ingestion_safe(self, day_id: str) -> None:
        try:
            self.run_ingestion(day_id)
            if self.auto_analyze:
                self.run_analysis(day_id)
                if self.auto_plan:
                    self.run_planning(day_id)
                    if self.auto_render:
                        self.run_rendering(day_id)
                        if self.auto_qc:
                            self.run_qc(day_id)
        except ClaudeUsageLimitError:
            logger.warning("Pipeline paused at Claude usage limit for %s", day_id)
            self._notify(notify_claude_usage_paused, day_id)
        except QualityControlError:
            logger.error("Pipeline stopped at QC gate for %s", day_id)
        except Exception as exc:
            logger.exception("Background pipeline failed for %s", day_id)
            self._notify(notify_job_failed, day_id, str(exc))

    def run_ingestion(self, day_id: str) -> list[SourceClip]:
        """Execute Milestone 2 ingestion and source manifest generation for day_id."""
        with self._lock:
            self.ssd.verify_ssd()
            has_space, space_msg = self.ssd.has_sufficient_space()
            if not has_space:
                self.db.update_job_state(day_id, JobState.NEEDS_ATTENTION, space_msg)
                raise IngestionError(space_msg)

            assert self.ssd.originals_dir is not None
            manifest_dir = (
                self.ssd.workspace_dir / "ANALYSIS"
                if self.ssd.workspace_dir
                else None
            )
            tracked = self.db.get_incoming_files(day_id=day_id)
            candidate_paths = [
                Path(item["filepath"])
                for item in tracked
                if item["status"] in ("DETECTED", "INGESTED")
            ]

            if not candidate_paths:
                raise IngestionError(f"No tracked incoming files found for {day_id}")

            pipeline = IngestionPipeline(
                db=self.db,
                originals_dir=self.ssd.originals_dir,
                manifest_dir=manifest_dir,
            )
            return pipeline.ingest_files(
                incoming_files=candidate_paths,
                day_id=day_id,
                target_state=JobState.INGESTED,
            )

    def run_analysis(self, day_id: str) -> AnalysisSummary:
        """Execute Milestone 3 local media intelligence for an ingested day."""
        with self._lock:
            self.ssd.verify_ssd()
            has_space, space_msg = self.ssd.has_sufficient_space()
            if not has_space:
                self.db.update_job_state(day_id, JobState.NEEDS_ATTENTION, space_msg)
                raise AnalysisError(space_msg)

            assert self.ssd.workspace_dir is not None
            analyzer = MediaAnalyzer(
                db=self.db,
                workspace_dir=self.ssd.workspace_dir,
                transcriber=self._transcriber,
                generate_proxies=self._generate_proxies,
            )
            return analyzer.analyze_day(day_id)

    def run_planning(self, day_id: str) -> EditPlan:
        """Execute Milestone 4 Claude editorial planning for an analyzed day."""
        with self._lock:
            self.ssd.verify_ssd()
            assert self.ssd.workspace_dir is not None
            editor = self._claude_editor or ClaudeEditor(
                db=self.db,
                workspace_dir=self.ssd.workspace_dir,
                assets_dir=self.ssd.assets_dir,
            )
            return editor.create_edit_plan(day_id)

    def run_rendering(self, day_id: str) -> RenderResult:
        """Execute Milestone 6 FFmpeg rendering for a planned day."""
        with self._lock:
            self.ssd.verify_ssd()
            engine = self._ffmpeg_engine or FFmpegEngine(
                db=self.db,
                ssd_manager=self.ssd,
            )
            return engine.render_day(day_id)

    def run_qc(self, day_id: str) -> QualityControlReport:
        """Execute Milestone 7 technical quality checks and send completion alerts."""
        with self._lock:
            self.ssd.verify_ssd()
            validator = self._qc_validator or QualityControlValidator(
                db=self.db,
                ssd_manager=self.ssd,
            )
            try:
                report = validator.validate_day(day_id, raise_on_fail=True)
                self._notify(
                    notify_job_complete,
                    day_id,
                    {
                        "resolution": report.actual_resolution,
                        "fps": report.actual_fps,
                        "duration": report.actual_duration_seconds,
                        "lufs": report.integrated_lufs,
                        "export_path": str(report.final_video_path),
                    },
                )
                return report
            except QualityControlError as exc:
                failures = exc.report.failures if exc.report else [str(exc)]
                self._notify(notify_qc_failed, day_id, failures)
                raise

    def resume_day(self, day_id: str, force: bool = True) -> dict:
        """Resume a job cleanly from its persisted checkpoint state without redoing completed stages."""
        with self._lock:
            job = self.db.get_job(day_id)
            if not job:
                raise ValueError(f"Job not found: {day_id}")

            state = job["state"]
            if not force and job.get("retry_count", 0) >= MAX_STAGE_RETRIES:
                msg = f"Retry limit reached ({job['retry_count']}/{MAX_STAGE_RETRIES}) for {day_id}"
                self.db.update_job_state(day_id, JobState.NEEDS_ATTENTION, error_message=msg)
                raise RuntimeError(msg)

            meta = self.db.get_job_metadata(day_id)

            if state in (JobState.FOOTAGE_DETECTED, JobState.WAITING_FOR_DAILY_NOTE):
                raise RuntimeError(f"{day_id} is still waiting for its daily brief before resuming.")

            if state in (JobState.INGESTING, JobState.FAILED_INGEST) or (
                state == JobState.NEEDS_ATTENTION and not meta.get("manifest_path")
            ):
                self.run_ingestion(day_id)
                state = self.db.get_job(day_id)["state"]

            if state == JobState.NEEDS_ATTENTION and not meta.get("analysis_summary_path") and self.auto_analyze:
                self.run_analysis(day_id)
                state = self.db.get_job(day_id)["state"]

            stages: list[tuple[bool, tuple[str, ...], Callable[[str], object]]] = [
                (
                    self.auto_analyze,
                    (JobState.INGESTED, JobState.ANALYZING, JobState.FAILED_ANALYSIS),
                    self.run_analysis,
                ),
                (
                    self.auto_plan,
                    (
                        JobState.ANALYZED,
                        JobState.CLAUDE_PLANNING,
                        JobState.VALIDATING_EDIT_PLAN,
                        JobState.WAITING_FOR_CLAUDE_USAGE,
                        JobState.FAILED_CLAUDE,
                    ),
                    self.run_planning,
                ),
                (
                    self.auto_render,
                    (JobState.PLAN_READY, JobState.RENDERING, JobState.FAILED_RENDER),
                    self.run_rendering,
                ),
                (
                    self.auto_qc,
                    (JobState.RENDERED, JobState.QUALITY_CHECK, JobState.FAILED_QC),
                    self.run_qc,
                ),
            ]
            for enabled, matching_states, runner in stages:
                if enabled and state in matching_states:
                    runner(day_id)
                    state = self.db.get_job(day_id)["state"]

            resumed = self.db.get_job(day_id)
            assert resumed is not None
            return resumed

    # ── Controlled Recovery for Late-Arriving Footage ─────────────

    def assign_recovery_to_new_day(self) -> Optional[str]:
        """Assign all RECOVERY_FLAGGED files to a safe open/new daily job."""
        with self._lock:
            recovery = self.db.get_recovery_files()
            if not recovery:
                return None

            self.ssd.verify_ssd()

            active = self.db.get_active_job()
            if active and active["state"] in JobState.OPEN_FOR_FOOTAGE_STATES:
                target_day = active["day_id"]
            else:
                # Never reuse a frozen job; only assign to a brand-new job if no frozen job blocks,
                # or create next sequential day cleanly once ready for recovery.
                target_day = self.db.create_job()
                export_dir = self.ssd.ensure_day_export_dirs(target_day)
                self.db.set_export_path(target_day, str(export_dir))

            for item in recovery:
                self.db.reassign_recovery_file(item["id"], target_day)

            tracked = self.db.get_incoming_files(day_id=target_day)
            job = self.db.get_job(target_day)
            if job:
                self.db.update_job_clips(target_day, len(tracked), job.get("total_duration", 0.0))
                self.db.update_job_state(target_day, JobState.WAITING_FOR_DAILY_NOTE)

            logger.info("Assigned %d recovery file(s) to %s", len(recovery), target_day)
            return target_day

    def dismiss_recovery_file(self, file_id: int) -> bool:
        """Dismiss a RECOVERY_FLAGGED item without deleting the file from disk."""
        with self._lock:
            return self.db.dismiss_recovery_file(file_id)
