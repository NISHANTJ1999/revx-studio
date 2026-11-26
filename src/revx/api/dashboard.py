"""FastAPI dashboard and API for REVX Studio.

Serves the local-only dashboard at http://127.0.0.1:8765 for:
  - Production status overview and job history
  - SSD connection status, capacity, and one-click setup
  - Incoming video tracking, source manifest inspection, and recovery controls
  - Daily creative note & in-browser voice-note recording submission
  - Final export location display
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from revx.constants import LOG_DIR, JobState
from revx.models import SSDStatus
from revx.notifications import (
    clear_discord_webhook_url,
    load_discord_webhook_url,
    mask_discord_webhook_url,
    notify,
    save_discord_webhook_url,
)
from revx.storage.database import RevxDatabase
from revx.storage.file_watcher import is_supported_video_path
from revx.storage.ssd_manager import SSDManager

if TYPE_CHECKING:
    from revx.service import StudioService

logger = logging.getLogger("revx.api.dashboard")

_THIS_DIR = Path(__file__).parent.parent / "dashboard"
TEMPLATE_DIR = _THIS_DIR / "templates"
STATIC_DIR = _THIS_DIR / "static"


def create_app(
    db: RevxDatabase,
    ssd_manager: SSDManager,
    on_note_submitted: Optional[Callable[[str, str], None]] = None,
    service: Optional[StudioService] = None,
) -> FastAPI:
    """Create the FastAPI dashboard application."""
    app = FastAPI(title="REVX Studio", version="0.1.0")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

    def _count_incoming() -> int:
        if ssd_manager.incoming_dir and ssd_manager.incoming_dir.exists():
            return sum(
                1
                for f in ssd_manager.incoming_dir.iterdir()
                if f.is_file() and is_supported_video_path(f)
            )
        return 0

    @app.get("/health")
    async def health():
        """Local health check endpoint."""
        ssd_status, ssd_info = ssd_manager.get_status()
        db_ok = db.check_integrity()
        return {
            "status": "ok" if db_ok else "degraded",
            "database": "ok" if db_ok else "error",
            "ssd_status": ssd_status.value,
            "ssd_volume": ssd_info.volume_name if ssd_info else None,
        }

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request, day: Optional[str] = None):
        """Main dashboard page (optionally viewing a specific DAY_NNN)."""
        ssd_status, ssd_info = ssd_manager.get_status()
        storage = ssd_manager.check_storage()
        incoming_count = _count_incoming()

        jobs = db.list_jobs(limit=10)
        active_job = db.get_active_job()
        latest_job = db.get_latest_job()
        recovery_files = db.get_recovery_files()
        selected_job = db.get_job(day) if day else None

        current_day = "No active job"
        production_state = "IDLE"
        progress_msg = "Waiting for footage in 01_INCOMING..."
        error_msg = None
        export_path = None
        tracked_files: list[dict] = []
        ingested_clips: list[dict] = []
        manifest_path: Optional[str] = None
        analysis_summary: Optional[dict] = None
        contact_sheet_indices: list[int] = []
        edit_plan: Optional[dict] = None
        timeline_data: Optional[dict] = None
        render_report: Optional[dict] = None
        has_thumbnail = False
        has_preview_video = False
        qc_report: Optional[dict] = None
        retry_count = 0
        meta: dict = {}

        display_job = selected_job or active_job or latest_job
        if display_job:
            current_day = display_job["day_id"]
            production_state = display_job["state"]
            progress_msg = _state_to_message(display_job["state"])
            error_msg = display_job.get("error_message")
            export_path = display_job.get("export_path")
            retry_count = int(display_job.get("retry_count") or 0)
            tracked_files = db.get_incoming_files(day_id=current_day)
            ingested_clips = db.get_clips_for_day(current_day)
            meta = db.get_job_metadata(current_day)
            manifest_path = meta.get("manifest_path")
            summary_path = meta.get("analysis_summary_path")
            if summary_path and Path(summary_path).exists():
                analysis_summary = json.loads(Path(summary_path).read_text(encoding="utf-8"))
                contact_sheet_indices = list(
                    range(1, len(analysis_summary.get("contact_sheets", [])) + 1)
                )
            plan_path = meta.get("edit_plan_path")
            if plan_path and Path(plan_path).exists():
                edit_plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
            timeline_path = meta.get("timeline_path")
            if timeline_path and Path(timeline_path).exists():
                timeline_data = json.loads(Path(timeline_path).read_text(encoding="utf-8"))
            report_path = meta.get("render_report_path")
            if report_path and Path(report_path).exists():
                render_report = json.loads(Path(report_path).read_text(encoding="utf-8"))
                thumb_p = render_report.get("thumbnail_path")
                has_thumbnail = bool(thumb_p and Path(thumb_p).exists())
                preview_p = render_report.get("preview_video_path")
                has_preview_video = bool(preview_p and Path(preview_p).exists())
            qc_path = meta.get("qc_report_path")
            if qc_path and Path(qc_path).exists():
                qc_report = json.loads(Path(qc_path).read_text(encoding="utf-8"))

        available_volumes = (
            ssd_manager.list_external_volumes() if not ssd_manager.is_configured else []
        )
        discord_url = load_discord_webhook_url()

        needs_note = bool(
            ssd_manager.is_configured
            and not selected_job
            and (
                active_job is None
                or active_job["state"] in JobState.OPEN_FOR_FOOTAGE_STATES
            )
        )
        has_detected_clips = bool(
            active_job and len(db.get_incoming_files(day_id=active_job["day_id"])) > 0
        )

        ssd_total_num = float(storage["total_gb"] or 0.0)
        ssd_free_num = float(storage["free_gb"] or 0.0)
        ssd_used_pct = (
            min(100, max(0, int(round(((ssd_total_num - ssd_free_num) / ssd_total_num) * 100))))
            if ssd_total_num > 0
            else 0
        )
        pipeline_steps = _compute_pipeline_steps(production_state, meta)

        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "current_day": current_day,
                "selected_day": day,
                "ssd_configured": ssd_manager.is_configured,
                "ssd_status": ssd_status.value,
                "ssd_connected": ssd_status == SSDStatus.CONNECTED,
                "ssd_volume_name": ssd_info.volume_name if ssd_info else "Not Connected",
                "ssd_free_gb": f"{storage['free_gb']:.1f}",
                "ssd_total_gb": f"{storage['total_gb']:.1f}",
                "ssd_used_pct": ssd_used_pct,
                "storage_status": storage["status"],
                "storage_message": storage["message"],
                "incoming_count": incoming_count,
                "tracked_files": tracked_files,
                "ingested_clips": ingested_clips,
                "manifest_path": manifest_path,
                "analysis_summary": analysis_summary,
                "contact_sheet_indices": contact_sheet_indices,
                "edit_plan": edit_plan,
                "timeline_data": timeline_data,
                "can_retry_plan": production_state
                in (
                    JobState.ANALYZED,
                    JobState.FAILED_CLAUDE,
                    JobState.WAITING_FOR_CLAUDE_USAGE,
                ),
                "render_report": render_report,
                "has_thumbnail": has_thumbnail,
                "has_preview_video": has_preview_video,
                "can_render": edit_plan is not None
                and production_state in (JobState.PLAN_READY, JobState.FAILED_RENDER),
                "qc_report": qc_report,
                "can_qc": production_state in (JobState.RENDERED, JobState.FAILED_QC),
                "can_resume": production_state
                in (
                    JobState.FAILED_INGEST,
                    JobState.FAILED_ANALYSIS,
                    JobState.FAILED_CLAUDE,
                    JobState.FAILED_RENDER,
                    JobState.FAILED_QC,
                    JobState.WAITING_FOR_CLAUDE_USAGE,
                    JobState.NEEDS_ATTENTION,
                ),
                "retry_count": retry_count,
                "recovery_files": recovery_files,
                "production_state": production_state,
                "progress_msg": progress_msg,
                "pipeline_steps": pipeline_steps,
                "error_msg": error_msg,
                "export_path": export_path,
                "jobs": jobs,
                "active_job": active_job,
                "display_job": display_job,
                "needs_note": needs_note,
                "has_detected_clips": has_detected_clips,
                "incoming_dir_hint": str(ssd_manager.incoming_dir) if ssd_manager.incoming_dir else "01_INCOMING",
                "available_volumes": available_volumes,
                "discord_configured": bool(discord_url),
                "discord_masked": mask_discord_webhook_url(discord_url) if discord_url else None,
            },
        )

    @app.post("/submit-note")
    async def submit_note(
        creative_note: str = Form(""),
        voice_note: Optional[UploadFile] = File(None),
    ):
        """Submit or pre-save the daily creative note / voice note for Claude."""
        note_text = creative_note.strip()
        has_voice = bool(voice_note and voice_note.filename)
        if not note_text and not has_voice:
            return RedirectResponse(url="/", status_code=303)

        active_job = db.get_active_job()
        if active_job and active_job["state"] not in JobState.OPEN_FOR_FOOTAGE_STATES:
            return RedirectResponse(url="/", status_code=303)

        if not active_job:
            day_id = db.create_job()
            db.update_job_state(day_id, JobState.WAITING_FOR_DAILY_NOTE)
            if ssd_manager.is_configured:
                try:
                    export_dir = ssd_manager.ensure_day_export_dirs(day_id)
                    db.set_export_path(day_id, str(export_dir))
                except RuntimeError:
                    pass
        else:
            day_id = active_job["day_id"]

        voice_note_path: Optional[str] = None
        if voice_note and voice_note.filename:
            workspace = ssd_manager.workspace_dir
            if workspace:
                voice_dir = workspace / "TRANSCRIPTS" / "voice_notes"
                voice_dir.mkdir(parents=True, exist_ok=True)
                ext = Path(voice_note.filename).suffix or ".webm"
                dest = voice_dir / f"{day_id}_voice{ext}"
                content = await voice_note.read()
                if content:
                    dest.write_bytes(content)
                    voice_note_path = str(dest)
                    logger.info("Saved voice note: %s (%d bytes)", dest, len(content))

        if not note_text and voice_note_path:
            note_text = "(Voice note submitted — pending transcription)"

        has_clips = len(db.get_incoming_files(day_id=day_id)) > 0

        if service is not None:
            service.submit_daily_note(
                day_id,
                note_text,
                voice_note_path=voice_note_path,
                run_async=True,
                auto_ingest=has_clips,
            )
        else:
            db.set_creative_note(day_id, note_text, voice_note_path=voice_note_path)
            logger.info("Creative note submitted for %s: %s", day_id, note_text[:100])
            if on_note_submitted:
                on_note_submitted(day_id, note_text)

        return RedirectResponse(url="/", status_code=303)

    @app.post("/recovery/assign-next-day")
    async def recovery_assign_next_day():
        """Assign RECOVERY_FLAGGED files into a safe open/new day job."""
        if service is not None:
            service.assign_recovery_to_new_day()
        return RedirectResponse(url="/", status_code=303)

    @app.post("/recovery/dismiss/{file_id}")
    async def recovery_dismiss(file_id: int):
        """Dismiss a flagged recovery file from queue without deleting from disk."""
        if service is not None:
            service.dismiss_recovery_file(file_id)
        else:
            db.dismiss_recovery_file(file_id)
        return RedirectResponse(url="/", status_code=303)

    @app.get("/api/status")
    async def api_status():
        """JSON status endpoint for dashboard polling and health monitoring."""
        ssd_status, ssd_info = ssd_manager.get_status()
        storage = ssd_manager.check_storage()
        active_job = db.get_active_job()
        latest_job = db.get_latest_job()
        recovery_files = db.get_recovery_files()

        return {
            "ssd": {
                "configured": ssd_manager.is_configured,
                "status": ssd_status.value,
                "volume_name": ssd_info.volume_name if ssd_info else None,
                "free_gb": storage["free_gb"],
                "total_gb": storage["total_gb"],
                "storage_status": storage["status"],
                "message": storage["message"],
            },
            "incoming_files": _count_incoming(),
            "recovery_flagged": len(recovery_files),
            "active_job": active_job,
            "latest_job": latest_job,
            "discord_configured": bool(load_discord_webhook_url()),
            "pipeline_steps": _compute_pipeline_steps(
                (active_job or latest_job)["state"] if (active_job or latest_job) else "IDLE",
                db.get_job_metadata((active_job or latest_job)["day_id"]) if (active_job or latest_job) else {},
            ),
            "progress_msg": _state_to_message(
                (active_job or latest_job)["state"] if (active_job or latest_job) else "IDLE"
            )
            if (active_job or latest_job)
            else "Waiting for footage in 01_INCOMING...",
        }

    @app.get("/api/jobs")
    async def api_jobs():
        """List production jobs."""
        return {"jobs": db.list_jobs(limit=50)}

    @app.get("/api/job/{day_id}")
    async def api_job_detail(day_id: str):
        """Get details, incoming files, and ingested clips for a specific job."""
        job = db.get_job(day_id)
        if not job:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        clips = db.get_clips_for_day(day_id)
        incoming = db.get_incoming_files(day_id=day_id)
        meta = db.get_job_metadata(day_id)
        return {
            "job": job,
            "metadata": meta,
            "incoming_files": incoming,
            "clips": clips,
        }

    @app.get("/api/job/{day_id}/manifest")
    async def api_job_manifest(day_id: str):
        """Return the immutable source_manifest.json for day_id if generated."""
        job = db.get_job(day_id)
        if not job:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        meta = db.get_job_metadata(day_id)
        manifest_path = meta.get("manifest_path")
        if manifest_path and Path(manifest_path).exists():
            return json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        return JSONResponse({"error": "Manifest not generated yet"}, status_code=404)

    @app.get("/api/job/{day_id}/analysis")
    async def api_job_analysis(day_id: str):
        """Return Milestone 3 analysis summary and media catalog for day_id."""
        job = db.get_job(day_id)
        if not job:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        meta = db.get_job_metadata(day_id)
        summary_path = meta.get("analysis_summary_path")
        if not summary_path or not Path(summary_path).exists():
            return JSONResponse({"error": "Analysis not generated yet"}, status_code=404)
        summary = json.loads(Path(summary_path).read_text(encoding="utf-8"))
        catalog_path = summary.get("media_catalog_path")
        catalog = (
            json.loads(Path(catalog_path).read_text(encoding="utf-8"))
            if catalog_path and Path(catalog_path).exists()
            else None
        )
        return {"summary": summary, "media_catalog": catalog}

    @app.get("/api/job/{day_id}/transcript")
    async def api_job_transcript(day_id: str):
        """Return Milestone 3 Whisper transcript JSON for day_id."""
        meta = db.get_job_metadata(day_id)
        tr_path = meta.get("transcript_path")
        if tr_path and Path(tr_path).exists():
            return json.loads(Path(tr_path).read_text(encoding="utf-8"))
        return JSONResponse({"error": "Transcript not generated yet"}, status_code=404)

    @app.get("/api/job/{day_id}/contact-sheet/{sheet_num}")
    async def api_job_contact_sheet(day_id: str, sheet_num: int):
        """Serve a generated storyboard contact sheet JPEG for day_id."""
        if sheet_num < 1:
            return JSONResponse({"error": "Invalid sheet number"}, status_code=400)
        workspace = ssd_manager.workspace_dir
        if not workspace:
            return JSONResponse({"error": "SSD disconnected"}, status_code=503)
        frames_dir = (workspace / "FRAMES" / day_id).resolve()
        sheet_path = (frames_dir / f"contact_sheet_{sheet_num:03d}.jpg").resolve()
        if sheet_path.parent != frames_dir or not sheet_path.exists():
            return JSONResponse({"error": "Contact sheet not found"}, status_code=404)
        return FileResponse(path=str(sheet_path), media_type="image/jpeg")

    @app.get("/api/job/{day_id}/edit-plan")
    async def api_job_edit_plan(day_id: str):
        """Return the validated DAY_NNN_EDIT_PLAN.json for day_id."""
        meta = db.get_job_metadata(day_id)
        plan_path = meta.get("edit_plan_path")
        if plan_path and Path(plan_path).exists():
            return json.loads(Path(plan_path).read_text(encoding="utf-8"))
        return JSONResponse({"error": "Edit plan not generated yet"}, status_code=404)

    @app.post("/job/{day_id}/plan")
    async def trigger_job_plan(day_id: str):
        """Trigger or resume Claude edit-plan generation without re-ingesting."""
        if service is not None:
            def _run() -> None:
                try:
                    service.run_planning(day_id)
                except Exception:
                    logger.exception("Manual plan retry failed for %s", day_id)

            threading.Thread(target=_run, daemon=True, name=f"plan-{day_id}").start()
        return RedirectResponse(url="/", status_code=303)

    @app.get("/api/job/{day_id}/render-report")
    async def api_job_render_report(day_id: str):
        """Return Milestone 6 render report JSON for day_id."""
        meta = db.get_job_metadata(day_id)
        report_path = meta.get("render_report_path")
        if report_path and Path(report_path).exists():
            return json.loads(Path(report_path).read_text(encoding="utf-8"))
        return JSONResponse({"error": "Render report not generated yet"}, status_code=404)

    @app.get("/api/job/{day_id}/srt")
    async def api_job_srt(day_id: str):
        """Serve the rendered timeline-aligned SRT captions file for day_id."""
        meta = db.get_job_metadata(day_id)
        srt_path = meta.get("srt_path")
        if srt_path and Path(srt_path).exists():
            return FileResponse(path=str(srt_path), media_type="text/plain; charset=utf-8")
        return JSONResponse({"error": "SRT captions not generated yet"}, status_code=404)

    @app.get("/api/job/{day_id}/thumbnail")
    async def api_job_thumbnail(day_id: str):
        """Serve the rendered highlight thumbnail JPEG for day_id."""
        meta = db.get_job_metadata(day_id)
        thumb_path = meta.get("thumbnail_path")
        if thumb_path and Path(thumb_path).exists():
            return FileResponse(path=str(thumb_path), media_type="image/jpeg")
        return JSONResponse({"error": "Thumbnail not generated yet"}, status_code=404)

    @app.get("/api/job/{day_id}/preview-video")
    async def api_job_preview_video(day_id: str):
        """Stream the 1080p review preview MP4 with range support for in-browser playback."""
        meta = db.get_job_metadata(day_id)
        preview_path = meta.get("preview_video_path")
        if preview_path and Path(preview_path).exists():
            return FileResponse(path=str(preview_path), media_type="video/mp4")
        return JSONResponse({"error": "1080p preview video not generated yet"}, status_code=404)

    @app.get("/api/job/{day_id}/timeline")
    async def api_job_timeline(day_id: str):
        """Return resolved ExecutionTimeline JSON for interactive timeline scrubbing."""
        meta = db.get_job_metadata(day_id)
        tl_path = meta.get("timeline_path")
        if tl_path and Path(tl_path).exists():
            return json.loads(Path(tl_path).read_text(encoding="utf-8"))
        return JSONResponse({"error": "Timeline not generated yet"}, status_code=404)

    @app.get("/api/logs")
    async def api_logs(lines: int = 80):
        """Return recent redacted lines from REVX Studio's rotating log file."""
        limit = max(10, min(300, lines))
        log_file = LOG_DIR / "revx_studio.log"
        if not log_file.exists():
            return {"lines": []}
        raw = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
        safe_lines = [
            (line.split("webhooks/")[0] + "webhooks/<REDACTED>") if "webhooks/" in line else line
            for line in raw
        ]
        return {"lines": safe_lines}

    @app.post("/job/{day_id}/render")
    async def trigger_job_render(day_id: str):
        """Trigger or retry Milestone 6 FFmpeg rendering without re-planning."""
        if service is not None:
            def _run() -> None:
                try:
                    service.run_rendering(day_id)
                except Exception:
                    logger.exception("Manual render failed for %s", day_id)

            threading.Thread(target=_run, daemon=True, name=f"render-{day_id}").start()
        return RedirectResponse(url="/", status_code=303)

    @app.get("/api/job/{day_id}/qc")
    async def api_job_qc(day_id: str):
        """Return Milestone 7 QC validation report JSON for day_id."""
        meta = db.get_job_metadata(day_id)
        qc_path = meta.get("qc_report_path")
        if qc_path and Path(qc_path).exists():
            return json.loads(Path(qc_path).read_text(encoding="utf-8"))
        return JSONResponse({"error": "QC report not generated yet"}, status_code=404)

    @app.post("/job/{day_id}/qc")
    async def trigger_job_qc(day_id: str):
        """Run or re-run Milestone 7 quality control validation for day_id."""
        if service is not None:
            def _run() -> None:
                try:
                    service.run_qc(day_id)
                except Exception:
                    logger.exception("Manual QC run failed for %s", day_id)

            threading.Thread(target=_run, daemon=True, name=f"qc-{day_id}").start()
        return RedirectResponse(url="/", status_code=303)

    @app.post("/job/{day_id}/resume")
    async def trigger_job_resume(day_id: str):
        """Resume an interrupted or failed daily job from its saved checkpoint."""
        if service is not None:
            def _run() -> None:
                try:
                    service.resume_day(day_id, force=True)
                except Exception:
                    logger.exception("Checkpoint resume failed for %s", day_id)

            threading.Thread(target=_run, daemon=True, name=f"resume-{day_id}").start()
        return RedirectResponse(url="/", status_code=303)

    @app.get("/api/volumes")
    async def api_volumes():
        """List available external volumes detected via diskutil."""
        return {"volumes": ssd_manager.list_external_volumes()}

    @app.post("/api/setup-ssd")
    async def api_setup_ssd(volume_path: str = Form(...)):
        """Configure the external SSD and redirect or return JSON."""
        try:
            info = ssd_manager.setup_ssd(volume_path)
            return {
                "status": "ok",
                "volume": info.volume_name,
                "uuid": info.volume_uuid,
                "free_gb": info.free_gb,
            }
        except Exception as exc:
            return JSONResponse({"status": "error", "message": str(exc)}, status_code=400)

    @app.post("/api/setup-discord")
    async def api_setup_discord(webhook_url: str = Form(""), action: str = Form("save")):
        """Save or clear a Discord webhook URL cleanly."""
        if action == "clear":
            clear_discord_webhook_url()
            return {"status": "ok", "configured": False}
        try:
            save_discord_webhook_url(webhook_url)
            return {
                "status": "ok",
                "configured": True,
                "masked_url": mask_discord_webhook_url(webhook_url),
            }
        except ValueError as exc:
            return JSONResponse({"status": "error", "message": str(exc)}, status_code=400)

    @app.post("/discord/configure")
    async def configure_discord_form(webhook_url: str = Form(""), action: str = Form("save")):
        """Dashboard HTML form endpoint to save, clear, or test Discord webhook."""
        if action == "clear":
            clear_discord_webhook_url()
        elif action == "test":
            notify(
                title="REVX Studio",
                message="Test alert from REVX Studio dashboard.",
                subtitle="Notification Check",
            )
        elif webhook_url.strip():
            try:
                save_discord_webhook_url(webhook_url)
                notify(
                    title="REVX Studio",
                    message="Discord notifications connected! You will receive 4K export, QC, Claude checkpoint, and SSD alerts here.",
                    subtitle="Webhook Connected",
                )
            except ValueError as exc:
                return JSONResponse({"status": "error", "message": str(exc)}, status_code=400)
        return RedirectResponse(url="/", status_code=303)

    @app.post("/api/test-discord")
    async def api_test_discord():
        """Send a test notification to macOS & configured Discord webhook."""
        url = load_discord_webhook_url()
        if not url:
            return JSONResponse(
                {"status": "error", "message": "Discord webhook is not configured"},
                status_code=400,
            )
        sent = notify(
            title="REVX Studio",
            message="Test alert from REVX Studio.",
            subtitle="Notification Check",
            discord_fields={"Webhook": mask_discord_webhook_url(url)},
        )
        return {"status": "ok" if sent else "failed", "sent": sent}

    return app


def _state_to_message(state: str) -> str:
    """Convert a job state to a human-readable progress message."""
    messages = {
        JobState.FOOTAGE_DETECTED: "New footage detected, preparing daily job...",
        JobState.WAITING_FOR_DAILY_NOTE: "Waiting for your daily story note...",
        JobState.INGESTING: "Ingesting, hashing, and sorting footage chronologically...",
        JobState.INGESTED: "Footage ingested and chronological manifest verified.",
        JobState.ANALYZING: "Analyzing scenes, quality, frames, and local Whisper transcripts...",
        JobState.ANALYZED: "Local media analysis & storyboard complete — ready for Claude.",
        JobState.CLAUDE_PLANNING: "Claude Code CLI is crafting the chronological edit plan...",
        JobState.VALIDATING_EDIT_PLAN: "Validating chronological edit plan and safety constraints...",
        JobState.PLAN_READY: "Validated edit plan ready — starting FFmpeg render.",
        JobState.RENDERING: "Rendering your vlog in 4K...",
        JobState.RENDERED: "4K & 1080p renders complete — awaiting final quality check.",
        JobState.QUALITY_CHECK: "Running technical quality checks...",
        JobState.READY_FOR_REVIEW: "Your vlog is ready for review!",
        JobState.FAILED_INGEST: "Ingestion failed. Original footage is safe.",
        JobState.FAILED_ANALYSIS: "Analysis failed. Check logs.",
        JobState.FAILED_CLAUDE: "Claude planning failed.",
        JobState.FAILED_RENDER: "Rendering failed. Original footage is safe.",
        JobState.FAILED_QC: "Quality check failed.",
        JobState.PAUSED_SSD_DISCONNECTED: "SSD disconnected. Reconnect external SSD to resume.",
        JobState.WAITING_FOR_CLAUDE_USAGE: "Paused: waiting for Claude usage availability.",
        JobState.NEEDS_ATTENTION: "Needs attention. Check error banner or logs.",
    }
    return messages.get(state, state)


def _compute_pipeline_steps(state: str, meta: dict) -> list[dict[str, str]]:
    """Return ordered 8-stage pipeline statuses for UI progress rendering."""
    steps = [
        ("detect", "Detect"),
        ("brief", "Brief"),
        ("ingest", "Ingest"),
        ("analyze", "Analyze"),
        ("plan", "Claude AI"),
        ("render", "Render 4K"),
        ("qc", "QC Gate"),
        ("ready", "Ready"),
    ]
    if state == "IDLE":
        return [{"id": sid, "label": label, "status": "pending"} for sid, label in steps]

    active_idx_map = {
        JobState.FOOTAGE_DETECTED: 0,
        JobState.WAITING_FOR_DAILY_NOTE: 1,
        JobState.INGESTING: 2,
        JobState.INGESTED: 2,
        JobState.ANALYZING: 3,
        JobState.ANALYZED: 3,
        JobState.CLAUDE_PLANNING: 4,
        JobState.VALIDATING_EDIT_PLAN: 4,
        JobState.PLAN_READY: 4,
        JobState.RENDERING: 5,
        JobState.RENDERED: 5,
        JobState.QUALITY_CHECK: 6,
        JobState.READY_FOR_REVIEW: 7,
    }
    fail_idx_map = {
        JobState.FAILED_INGEST: 2,
        JobState.FAILED_ANALYSIS: 3,
        JobState.FAILED_CLAUDE: 4,
        JobState.WAITING_FOR_CLAUDE_USAGE: 4,
        JobState.FAILED_RENDER: 5,
        JobState.FAILED_QC: 6,
    }

    if state in fail_idx_map:
        cur = fail_idx_map[state]
        return [
            {
                "id": sid,
                "label": label,
                "status": "done" if i < cur else ("error" if i == cur else "pending"),
            }
            for i, (sid, label) in enumerate(steps)
        ]

    if state in (JobState.PAUSED_SSD_DISCONNECTED, JobState.NEEDS_ATTENTION):
        done_until = 1
        if meta.get("qc_report_path"):
            done_until = 6
        elif meta.get("render_report_path"):
            done_until = 5
        elif meta.get("edit_plan_path"):
            done_until = 4
        elif meta.get("analysis_summary_path"):
            done_until = 3
        elif meta.get("manifest_path"):
            done_until = 2
        return [
            {
                "id": sid,
                "label": label,
                "status": "done" if i < done_until else ("error" if i == done_until else "pending"),
            }
            for i, (sid, label) in enumerate(steps)
        ]

    cur = active_idx_map.get(state, 0)
    completed_state = state in (
        JobState.INGESTED,
        JobState.ANALYZED,
        JobState.PLAN_READY,
        JobState.RENDERED,
        JobState.READY_FOR_REVIEW,
    )
    return [
        {
            "id": sid,
            "label": label,
            "status": (
                "done"
                if (i < cur or (i == cur and completed_state))
                else ("active" if i == cur else "pending")
            ),
        }
        for i, (sid, label) in enumerate(steps)
    ]
