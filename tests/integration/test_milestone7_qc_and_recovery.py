"""Milestone 7 integration tests: full M1->M7 QC gate, notifications & checkpoint resume."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from revx.agent.claude_editor import ClaudeEditor
from revx.api.dashboard import create_app
from revx.constants import JobState
from revx.media.transcriber import Transcriber
from revx.models import IncomingFile, TranscriptSegment
from revx.quality_control import QualityControlError
from revx.service import StudioService


class _RideSpeechStub:
    def transcribe_wav(self, wav_path: Path, clip_id: str) -> tuple[Optional[str], list[TranscriptSegment]]:
        if clip_id.endswith("CLIP_002"):
            return "en", [
                TranscriptSegment(
                    segment_id=f"{clip_id}_T001",
                    clip_id=clip_id,
                    start_time=0.1,
                    end_time=1.0,
                    text="Ridge wind is clear today!",
                    language="en",
                    confidence=0.95,
                )
            ]
        return "en", []


def _make_clip(path: Path, creation_time: datetime, duration: float = 1.6) -> Path:
    iso_ts = creation_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=410:sample_rate=48000",
            "-t",
            f"{duration:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-metadata",
            f"creation_time={iso_ts}",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _make_plan_runner(resolution: str = "1920x1080"):
    def runner(cmd):
        plan = {
            "day_id": "DAY_001",
            "story_summary": "Dawn roll-out and clear mountain valley ridge.",
            "main_highlight": "Valley overlook run",
            "opening_hook_style": "quiet_dawn_cold_start",
            "target_duration": 2.4,
            "timeline_fps": 30.0,
            "resolution": resolution,
            "source_manifest_version": 1,
            "segment_sequence": [
                {
                    "source_clip_id": "DAY_001_CLIP_001",
                    "source_order": 1,
                    "start_time": 0.0,
                    "end_time": 1.3,
                    "storytelling_role": "opening",
                    "transition_type": "cut",
                    "playback_speed": 1.0,
                    "audio_treatment": "keep_engine",
                },
                {
                    "source_clip_id": "DAY_001_CLIP_002",
                    "source_order": 2,
                    "start_time": 0.0,
                    "end_time": 1.3,
                    "storytelling_role": "highlight",
                    "transition_type": "cut",
                    "playback_speed": 1.0,
                    "audio_treatment": "keep_dialogue",
                },
            ],
            "music_selection": {"enabled": False, "style_notes": "Natural sound", "cues": []},
            "subtitle_configuration": {"enabled": True, "burn_in_dialogue": True, "languages": ["en"], "font_size": 36},
            "color_configuration": {"apply_dlog_m_lut": False, "contrast": 1.02, "saturation": 1.02},
            "title_configuration": {"opening_title": "Valley Ridge", "show_day_badge": True, "display_seconds": 1.2},
            "ending_configuration": {"closing_caption": "Ride Safe", "fade_out_seconds": 0.6},
        }
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"type": "result", "is_error": False, "structured_output": plan}),
            stderr="",
        )

    return runner


@pytest.mark.integration
class TestMilestone7QCGateAndRecovery:
    """End-to-end verification from M1 incoming drop through M7 QC READY_FOR_REVIEW & checkpoints."""

    def test_full_m1_to_m7_ready_for_review_and_notification(self, db, ssd_manager, monkeypatch):
        osascript_calls: list[list[str]] = []
        real_run = subprocess.run

        def _spy_osascript(cmd, *args, **kwargs):
            if cmd and cmd[0] == "osascript":
                osascript_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", _spy_osascript)

        base = datetime(2026, 11, 26, 6, 45, 0)
        c1 = _make_clip(ssd_manager.incoming_dir / "DJI_20261126064500_0001_D.MP4", base)
        c2 = _make_clip(ssd_manager.incoming_dir / "DJI_20261126074500_0002_D.MP4", base + timedelta(hours=1))

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            assets_dir=ssd_manager.assets_dir,
            cli_runner=_make_plan_runner("1920x1080"),
            claude_bin="/usr/local/bin/claude",
        )
        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            auto_analyze=True,
            transcriber=Transcriber(backend=_RideSpeechStub()),
            generate_proxies=False,
            auto_plan=True,
            claude_editor=editor,
            auto_render=True,
            auto_qc=True,
            notifications_enabled=True,
        )

        for p in (c1, c2):
            service.handle_incoming_file(
                IncomingFile(filename=p.name, filepath=p, size_bytes=p.stat().st_size, is_stable=True)
            )

        service.submit_daily_note("DAY_001", "Early ride across the ridge.", run_async=False, auto_ingest=True)

        job = db.get_job("DAY_001")
        assert job["state"] == JobState.READY_FOR_REVIEW
        assert job["error_message"] is None

        qc_json = ssd_manager.exports_dir / "DAY_001" / "METADATA" / "DAY_001_qc_report.json"
        assert qc_json.exists()
        qc_data = json.loads(qc_json.read_text(encoding="utf-8"))
        assert qc_data["passed"] is True
        assert qc_data["actual_resolution"] == "1920x1080"
        assert any("ready for review" in " ".join(cmd).lower() for cmd in osascript_calls)

        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        client = TestClient(app)
        assert "Quality Control Gate — DAY_001 (PASSED)" in client.get("/").text
        assert client.get("/api/job/DAY_001/qc").status_code == 200

    def test_failed_qc_checkpoint_resume_only_reruns_qc(self, db, ssd_manager, monkeypatch):
        notifications: list[str] = []
        real_run = subprocess.run

        def _spy_osascript(cmd, *args, **kwargs):
            if cmd and cmd[0] == "osascript":
                notifications.append(cmd[2])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", _spy_osascript)

        base = datetime(2026, 11, 26, 7, 0, 0)
        c1 = _make_clip(ssd_manager.incoming_dir / "DJI_20261126070000_0001_D.MP4", base)
        c2 = _make_clip(ssd_manager.incoming_dir / "DJI_20261126080000_0002_D.MP4", base + timedelta(hours=1))

        claude_calls = {"count": 0}

        def counting_runner(cmd):
            claude_calls["count"] += 1
            return _make_plan_runner("1920x1080")(cmd)

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            assets_dir=ssd_manager.assets_dir,
            cli_runner=counting_runner,
            claude_bin="/usr/local/bin/claude",
        )
        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            auto_analyze=True,
            transcriber=Transcriber(backend=_RideSpeechStub()),
            generate_proxies=False,
            auto_plan=True,
            claude_editor=editor,
            auto_render=True,
            auto_qc=False,  # Hold after M6 so we can inject a post-render SRT defect before M7
            notifications_enabled=True,
        )

        for p in (c1, c2):
            service.handle_incoming_file(
                IncomingFile(filename=p.name, filepath=p, size_bytes=p.stat().st_size, is_stable=True)
            )
        service.submit_daily_note("DAY_001", "Checkpoint recovery test.", run_async=False, auto_ingest=True)
        assert db.get_job("DAY_001")["state"] == JobState.RENDERED
        assert claude_calls["count"] == 1

        # Simulate bad SRT before running QC
        srt_path = Path(db.get_job_metadata("DAY_001")["srt_path"])
        original_srt = srt_path.read_text(encoding="utf-8")
        srt_path.write_text("", encoding="utf-8")

        service.auto_qc = True
        with pytest.raises(QualityControlError):
            service.run_qc("DAY_001")

        failed = db.get_job("DAY_001")
        assert failed["state"] == JobState.FAILED_QC
        assert failed["retry_count"] == 1
        assert any("qc failed" in n.lower() for n in notifications)

        # Dashboard shows failed QC + Checkpoint Resume button
        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        client = TestClient(app)
        html = client.get("/").text
        assert "Quality Control Gate — DAY_001 (FAILED)" in html
        assert "Resume From Checkpoint" in html

        # Fix the SRT and resume from checkpoint: must NOT re-invoke Claude CLI
        srt_path.write_text(original_srt, encoding="utf-8")
        resumed = service.resume_day("DAY_001", force=True)
        assert resumed["state"] == JobState.READY_FOR_REVIEW
        assert claude_calls["count"] == 1
        assert any("ready for review" in n.lower() for n in notifications)

        # Verify retry limit guard when force=False
        db.update_job_state("DAY_001", JobState.FAILED_QC)
        db.increment_retry("DAY_001")
        db.increment_retry("DAY_001")
        with pytest.raises(RuntimeError, match="Retry limit reached"):
            service.resume_day("DAY_001", force=False)
        assert db.get_job("DAY_001")["state"] == JobState.NEEDS_ATTENTION
