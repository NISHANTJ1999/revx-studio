"""Tests for the FastAPI dashboard and API endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from revx.api.dashboard import create_app
from revx.constants import JobState
from revx.media.transcriber import Transcriber
from revx.models import IncomingFile, TranscriptSegment
from revx.service import StudioService
from tests.fixtures.generate_media import generate_test_clip


@pytest.fixture
def client(db, ssd_manager):
    """Create a FastAPI TestClient backed by test DB and simulated SSD."""
    submitted = []

    def on_note(day_id: str, note: str):
        submitted.append((day_id, note))

    app = create_app(db=db, ssd_manager=ssd_manager, on_note_submitted=on_note)
    app.state.submitted_notes = submitted
    return TestClient(app)


class TestDashboardRoutes:
    """Test dashboard pages and JSON APIs."""

    def test_health_endpoint(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["database"] == "ok"
        assert data["ssd_status"] == "connected"

    def test_dashboard_idle(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert "REVX" in resp.text
        assert "SIMULATED_SSD" in resp.text

    def test_dashboard_with_active_job_and_note_submission(self, client, db, ssd_manager):
        day_id = db.create_job()
        db.update_job_state(day_id, JobState.WAITING_FOR_DAILY_NOTE)
        db.register_incoming_file(
            day_id=day_id,
            filename="DJI_0001.MP4",
            filepath="/fake/DJI_0001.MP4",
            size_bytes=1024 * 1024,
        )

        # Page renders note form
        resp = client.get("/")
        assert resp.status_code == 200
        assert "DAY_001" in resp.text
        assert "DJI_0001.MP4" in resp.text
        assert "Submit Daily Brief" in resp.text

        # Submit text + voice note
        resp = client.post(
            "/submit-note",
            data={"creative_note": "Rode across Spiti pass, river crossing was the highlight."},
            files={"voice_note": ("note.webm", b"fake-audio-bytes", "audio/webm")},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        job = db.get_job(day_id)
        assert "Spiti pass" in job["creative_note"]
        assert job["voice_note_path"] is not None
        assert Path(job["voice_note_path"]).exists()
        assert client.app.state.submitted_notes == [
            (day_id, "Rode across Spiti pass, river crossing was the highlight.")
        ]

    def test_api_status_and_jobs(self, client, db):
        day_id = db.create_job()
        resp = client.get("/api/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ssd"]["status"] == "connected"
        assert data["active_job"]["day_id"] == day_id

        jobs_resp = client.get("/api/jobs")
        assert jobs_resp.status_code == 200
        assert len(jobs_resp.json()["jobs"]) == 1

        detail_resp = client.get(f"/api/job/{day_id}")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["job"]["day_id"] == day_id

    def test_api_job_not_found(self, client):
        resp = client.get("/api/job/DAY_999")
        assert resp.status_code == 404

    def test_api_setup_ssd_rejects_internal_path(self, client):
        resp = client.post(
            "/api/setup-ssd",
            data={"volume_path": str(Path.home())},
        )
        assert resp.status_code == 400
        assert resp.json()["status"] == "error"

    def test_submit_note_with_service_triggers_ingestion_and_manifest(self, db, ssd_manager):
        service = StudioService(db=db, ssd_manager=ssd_manager, auto_analyze=False)
        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        svc_client = TestClient(app)

        clip_path = ssd_manager.incoming_dir / "DJI_20261126083000_0001_D.MP4"
        generate_test_clip(clip_path, duration=1.0, resolution="320x240")
        day_id = service.handle_incoming_file(
            IncomingFile(
                filename=clip_path.name,
                filepath=clip_path,
                size_bytes=clip_path.stat().st_size,
                is_stable=True,
            )
        )
        assert day_id == "DAY_001"

        resp = svc_client.post(
            "/submit-note",
            data={"creative_note": "Morning ride through fog."},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        # Poll briefly for background ingestion thread
        import time
        deadline = time.monotonic() + 10.0
        job = db.get_job(day_id)
        while time.monotonic() < deadline and job["state"] != JobState.INGESTED:
            time.sleep(0.1)
            job = db.get_job(day_id)

        assert job["state"] == JobState.INGESTED
        manifest_resp = svc_client.get(f"/api/job/{day_id}/manifest")
        assert manifest_resp.status_code == 200
        manifest = manifest_resp.json()
        assert manifest["day_id"] == day_id
        assert manifest["source_count"] == 1
        assert manifest["clips"][0]["clip_id"] == "DAY_001_CLIP_001"

        # Dashboard renders the source manifest table
        page = svc_client.get("/")
        assert "Chronological Source Manifest" in page.text
        assert "DAY_001_CLIP_001" in page.text

    def test_recovery_routes_assign_and_dismiss(self, db, ssd_manager):
        service = StudioService(db=db, ssd_manager=ssd_manager)
        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        svc_client = TestClient(app)

        day1 = db.create_job()
        db.update_job_state(day1, JobState.INGESTED)

        late1 = ssd_manager.incoming_dir / "DJI_0101.MP4"
        late2 = ssd_manager.incoming_dir / "DJI_0102.MP4"
        generate_test_clip(late1, duration=1.0, resolution="320x240")
        generate_test_clip(late2, duration=1.0, resolution="320x240")

        for p in (late1, late2):
            service.handle_incoming_file(
                IncomingFile(
                    filename=p.name,
                    filepath=p,
                    size_bytes=p.stat().st_size,
                    is_stable=True,
                )
            )

        recovery = db.get_recovery_files()
        assert len(recovery) == 2

        # Dismiss the first one
        resp = svc_client.post(f"/recovery/dismiss/{recovery[0]['id']}", follow_redirects=False)
        assert resp.status_code == 303
        assert len(db.get_recovery_files()) == 1

        # Assign remaining one to new day
        resp = svc_client.post("/recovery/assign-next-day", follow_redirects=False)
        assert resp.status_code == 303
        assert len(db.get_recovery_files()) == 0
        day2 = db.get_job("DAY_002")
        assert day2 is not None
        assert day2["state"] == JobState.WAITING_FOR_DAILY_NOTE
        assert day2["clip_count"] == 1

    def test_dashboard_serves_analysis_transcript_and_contact_sheet(self, db, ssd_manager):
        class _MiniWhisper:
            def transcribe_wav(self, wav_path, clip_id):
                return "en", [
                    TranscriptSegment(
                        segment_id=f"{clip_id}_T001",
                        clip_id=clip_id,
                        start_time=0.0,
                        end_time=0.8,
                        text="Testing canyon audio",
                        language="en",
                    )
                ]

        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            auto_analyze=True,
            transcriber=Transcriber(backend=_MiniWhisper()),
            generate_proxies=False,
            auto_plan=False,
            auto_render=False,
        )
        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        svc_client = TestClient(app)

        clip_path = ssd_manager.incoming_dir / "DJI_20261126093000_0001_D.MP4"
        generate_test_clip(clip_path, duration=1.5, resolution="320x240")
        day_id = service.handle_incoming_file(
            IncomingFile(
                filename=clip_path.name,
                filepath=clip_path,
                size_bytes=clip_path.stat().st_size,
                is_stable=True,
            )
        )
        service.submit_daily_note(day_id, "Canyon ride test", run_async=False, auto_ingest=True)

        assert svc_client.get(f"/api/job/{day_id}/analysis").status_code == 200
        assert svc_client.get(f"/api/job/{day_id}/transcript").status_code == 200
        sheet_resp = svc_client.get(f"/api/job/{day_id}/contact-sheet/1")
        assert sheet_resp.status_code == 200
        assert sheet_resp.headers["content-type"] == "image/jpeg"

        page = svc_client.get("/")
        assert "Local Media Intelligence" in page.text
        assert f"/api/job/{day_id}/contact-sheet/1" in page.text
        assert "Generate / Resume Claude Edit Plan" in page.text

    def test_dashboard_serves_edit_plan_and_manual_plan_trigger(self, db, ssd_manager):
        import json
        import subprocess

        from revx.agent.claude_editor import ClaudeEditor
        from revx.agent.memory import EditorialMemoryManager

        class _MiniWhisper:
            def transcribe_wav(self, wav_path, clip_id):
                return "en", []

        def _fake_cli(cmd):
            plan = {
                "day_id": "DAY_001",
                "story_summary": "Quick loop through foggy ridge.",
                "main_highlight": "Climbing the foggy switchbacks",
                "opening_hook_style": "ambient_engine_cold_open",
                "target_duration": 1.2,
                "timeline_fps": 30.0,
                "resolution": "3840x2160",
                "source_manifest_version": 1,
                "segment_sequence": [
                    {
                        "source_clip_id": "DAY_001_CLIP_001",
                        "source_order": 1,
                        "start_time": 0.0,
                        "end_time": 1.2,
                        "storytelling_role": "opening",
                        "transition_type": "cut",
                        "playback_speed": 1.0,
                        "audio_treatment": "keep_engine",
                    }
                ],
                "music_selection": {"enabled": False, "style_notes": "Natural sound", "cues": []},
                "subtitle_configuration": {"enabled": True, "burn_in_dialogue": True, "languages": ["en"], "font_size": 38},
                "color_configuration": {"apply_dlog_m_lut": True, "exposure_bias": 0.0, "contrast": 1.03, "saturation": 1.04, "shadow_lift": 0.0, "highlight_rolloff": 0.0},
                "title_configuration": {"opening_title": "Foggy Ridge", "show_day_badge": True, "display_seconds": 3.0},
                "ending_configuration": {"closing_caption": "See you tomorrow", "fade_out_seconds": 1.5},
            }
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"type": "result", "is_error": False, "structured_output": plan}), stderr=""
            )

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            assets_dir=ssd_manager.assets_dir,
            memory_manager=EditorialMemoryManager(ssd_manager.workspace_dir / "mem.json"),
            cli_runner=_fake_cli,
            claude_bin="/usr/local/bin/claude",
        )
        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            auto_analyze=True,
            transcriber=Transcriber(backend=_MiniWhisper()),
            generate_proxies=False,
            auto_plan=False,
            auto_render=False,
            claude_editor=editor,
        )
        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        svc_client = TestClient(app)

        clip_path = ssd_manager.incoming_dir / "DJI_20261126093000_0001_D.MP4"
        generate_test_clip(clip_path, duration=1.5, resolution="320x240")
        day_id = service.handle_incoming_file(
            IncomingFile(filename=clip_path.name, filepath=clip_path, size_bytes=clip_path.stat().st_size, is_stable=True)
        )
        service.submit_daily_note(day_id, "Foggy ride", run_async=False, auto_ingest=True)
        service.run_planning(day_id)

        plan_resp = svc_client.get(f"/api/job/{day_id}/edit-plan")
        assert plan_resp.status_code == 200
        assert plan_resp.json()["main_highlight"] == "Climbing the foggy switchbacks"

        page = svc_client.get("/")
        assert "Claude Edit Plan" in page.text
        assert "Climbing the foggy switchbacks" in page.text

    def test_interactive_pipeline_day_select_preview_timeline_and_logs(self, db, ssd_manager, tmp_path, monkeypatch):
        import json

        import revx.api.dashboard as dash_mod

        fake_log_dir = tmp_path / "logs"
        fake_log_dir.mkdir()
        (fake_log_dir / "revx_studio.log").write_text(
            "2026-11-26 INFO Starting REVX\n"
            "2026-11-26 INFO Posted to https://discord.com/api/webhooks/123/SUPERSECRET_TOKEN\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(dash_mod, "LOG_DIR", fake_log_dir)

        day_id = db.create_job()
        db.update_job_state(day_id, JobState.READY_FOR_REVIEW)

        preview_mp4 = tmp_path / "preview.mp4"
        generate_test_clip(preview_mp4, duration=1.0, resolution="320x240")
        timeline_json = tmp_path / "timeline.json"
        timeline_json.write_text(json.dumps({"day_id": day_id, "segments": []}), encoding="utf-8")
        render_rep = tmp_path / "render.json"
        render_rep.write_text(
            json.dumps(
                {
                    "day_id": day_id,
                    "final_video_path": str(preview_mp4),
                    "preview_video_path": str(preview_mp4),
                    "srt_path": str(tmp_path / "none.srt"),
                    "thumbnail_path": str(tmp_path / "none.jpg"),
                    "encoder_used": "h264_videotoolbox",
                    "duration_seconds": 1.0,
                    "resolution": "320x240",
                    "fps": 30.0,
                    "file_size_bytes": preview_mp4.stat().st_size,
                }
            ),
            encoding="utf-8",
        )
        db.update_job_metadata(
            day_id,
            {
                "preview_video_path": str(preview_mp4),
                "timeline_path": str(timeline_json),
                "render_report_path": str(render_rep),
            },
        )

        app = create_app(db=db, ssd_manager=ssd_manager)
        c = TestClient(app)

        status = c.get("/api/status").json()
        assert len(status["pipeline_steps"]) == 8
        assert status["pipeline_steps"][-1]["status"] == "done"

        logs = c.get("/api/logs?lines=20").json()["lines"]
        assert len(logs) == 2
        assert "SUPERSECRET_TOKEN" not in logs[1]
        assert "<REDACTED>" in logs[1]

        assert c.get(f"/api/job/{day_id}/preview-video").headers["content-type"] == "video/mp4"
        assert c.get(f"/api/job/{day_id}/timeline").json()["day_id"] == day_id

        html = c.get(f"/?day={day_id}").text
        assert "Autonomous Pipeline Progress" in html
        assert "All Workspace" in html
        assert "1080p Review Preview Player" in html
        assert "Live Engine Logs" in html

    def test_pre_footage_daily_brief_visible_and_preserves_until_clips_arrive(self, db, ssd_manager):
        service = StudioService(db=db, ssd_manager=ssd_manager, auto_analyze=False)
        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        c = TestClient(app)

        # Idle dashboard with 0 clips must STILL show where to enter today's story & highlight
        idle_html = c.get("/").text
        assert "What happened today?" in idle_html
        assert "Save Daily Brief" in idle_html

        # Pre-save note before copying clips
        resp = c.post(
            "/submit-note",
            data={"creative_note": "Highlight: overtook convoy on misty mountain hairpin."},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        job = db.get_job("DAY_001")
        assert job is not None
        assert job["state"] == JobState.WAITING_FOR_DAILY_NOTE
        assert "hairpin" in job["creative_note"]

        # Drop clip later -> attaches to DAY_001 cleanly and keeps note ready to launch
        clip_path = ssd_manager.incoming_dir / "DJI_20261126093000_0001_D.MP4"
        generate_test_clip(clip_path, duration=1.0, resolution="320x240")
        assigned = service.handle_incoming_file(
            IncomingFile(
                filename=clip_path.name,
                filepath=clip_path,
                size_bytes=clip_path.stat().st_size,
                is_stable=True,
            )
        )
        assert assigned == "DAY_001"
        ready_html = c.get("/").text
        assert "Submit Daily Brief" in ready_html
        assert "hairpin" in ready_html
