"""Milestone 6 integration tests: full M1->M6 pipeline and real 4K/1080p FFmpeg rendering."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from revx.agent.claude_editor import ClaudeEditor
from revx.api.dashboard import create_app
from revx.constants import JobState
from revx.editor.ffmpeg_engine import FFmpegEngine, RenderError
from revx.media.transcriber import Transcriber
from revx.models import IncomingFile, TranscriptSegment
from revx.service import StudioService


class _RideSpeechStub:
    def transcribe_wav(self, wav_path: Path, clip_id: str) -> tuple[Optional[str], list[TranscriptSegment]]:
        if clip_id.endswith("CLIP_002"):
            return "en", [
                TranscriptSegment(
                    segment_id=f"{clip_id}_T001",
                    clip_id=clip_id,
                    start_time=0.1,
                    end_time=0.9,
                    text="Smooth lean through the switchback!",
                    language="en",
                    confidence=0.96,
                )
            ]
        return "en", []


def _probe_json(video_path: Path) -> dict:
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout)


def _make_dlog_m_clip(path: Path, creation_time: datetime) -> Path:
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
            "sine=frequency=320:sample_rate=48000",
            "-t",
            "1.8",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p10le",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-metadata",
            f"creation_time={iso_ts}",
            "-metadata",
            "comment=DJI Osmo Action 4 D-Log M",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _make_rec709_clip(
    path: Path,
    creation_time: datetime,
    fps: int = 30,
    duration: float = 1.6,
    with_audio: bool = True,
) -> Path:
    iso_ts = creation_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=640x360:rate={fps}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", "sine=frequency=520:sample_rate=48000"])
    cmd.extend(
        [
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
        ]
    )
    if with_audio:
        cmd.extend(["-c:a", "aac", "-ar", "48000"])
    else:
        cmd.append("-an")
    cmd.extend(["-metadata", f"creation_time={iso_ts}", str(path)])
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def _make_local_music(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=196:sample_rate=48000",
            "-ac",
            "2",
            "-t",
            "8.0",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _write_test_cube_lut(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                "TITLE \"REVX Test D-Log M LUT\"",
                "LUT_3D_SIZE 2",
                "0.000 0.000 0.000",
                "1.000 0.000 0.000",
                "0.000 1.000 0.000",
                "1.000 1.000 0.000",
                "0.000 0.000 1.000",
                "1.000 0.000 1.000",
                "0.000 1.000 1.000",
                "1.000 0.980 0.960",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.integration
class TestMilestone6EndToEndRendering:
    """Real FFmpeg 4K VideoToolbox + 1080p Preview + Color LUT + Audio + Subtitle verification."""

    def test_end_to_end_4k_mixed_dlogm_rec709_slowmo_music_subtitles_and_preview(self, db, ssd_manager, tmp_path):
        base_time = datetime(2026, 11, 26, 7, 15, 0)
        incoming = ssd_manager.incoming_dir

        # Assets: local music & DJI D-Log M LUT
        _make_local_music(ssd_manager.assets_dir / "MUSIC" / "alpine_cruise.wav")
        _write_test_cube_lut(
            ssd_manager.assets_dir / "LUTS" / "DJI_Osmo_Action4_DLogM_to_Rec709.cube"
        )

        # Mixed incoming clips: 10-bit D-Log M + 60fps Rec.709 + silent Rec.709
        c1 = _make_dlog_m_clip(incoming / "DJI_20261126071500_0001_D.MP4", base_time)
        c2 = _make_rec709_clip(
            incoming / "DJI_20261126091500_0002_D.MP4",
            base_time + timedelta(hours=2),
            fps=60,
            duration=1.5,
            with_audio=True,
        )
        c3 = _make_rec709_clip(
            incoming / "DJI_20261126111500_0003_D.MP4",
            base_time + timedelta(hours=4),
            fps=30,
            duration=1.5,
            with_audio=False,
        )

        def claude_runner(cmd):
            plan = {
                "day_id": "DAY_001",
                "story_summary": "Dawn D-Log M departure, smooth slow-mo switchback, silent ridge outro.",
                "main_highlight": "Switchback above valley",
                "opening_hook_style": "quiet_dawn_cold_start",
                "target_duration": 4.2,
                "timeline_fps": 30.0,
                "resolution": "3840x2160",
                "source_manifest_version": 1,
                "segment_sequence": [
                    {
                        "source_clip_id": "DAY_001_CLIP_001",
                        "source_order": 1,
                        "start_time": 0.0,
                        "end_time": 1.5,
                        "storytelling_role": "opening",
                        "transition_type": "cut",
                        "playback_speed": 1.0,
                        "audio_treatment": "keep_engine",
                    },
                    {
                        "source_clip_id": "DAY_001_CLIP_002",
                        "source_order": 2,
                        "start_time": 0.0,
                        "end_time": 1.0,
                        "storytelling_role": "highlight",
                        "transition_type": "crossfade",
                        "playback_speed": 0.5,
                        "audio_treatment": "keep_dialogue",
                    },
                    {
                        "source_clip_id": "DAY_001_CLIP_003",
                        "source_order": 3,
                        "start_time": 0.0,
                        "end_time": 1.2,
                        "storytelling_role": "closing",
                        "transition_type": "dip_to_black",
                        "playback_speed": 1.0,
                        "audio_treatment": "ambient_low",
                    },
                ],
                "music_selection": {
                    "enabled": True,
                    "style_notes": "Warm local cruise bed ducked under dialogue",
                    "cues": [
                        {
                            "track_filename": "alpine_cruise.wav",
                            "style_tag": "ambient",
                            "start_timeline_seconds": 0.2,
                            "end_timeline_seconds": 3.8,
                            "volume_db": -16.0,
                            "duck_under_dialogue": True,
                        }
                    ],
                },
                "subtitle_configuration": {"enabled": True, "burn_in_dialogue": True, "languages": ["en"], "font_size": 38},
                "color_configuration": {
                    "apply_dlog_m_lut": True,
                    "exposure_bias": 0.05,
                    "contrast": 1.04,
                    "saturation": 1.04,
                    "shadow_lift": 0.01,
                    "highlight_rolloff": -0.02,
                },
                "title_configuration": {"opening_title": "High Switchbacks", "show_day_badge": True, "display_seconds": 1.8},
                "ending_configuration": {"closing_caption": "End of Day 1", "fade_out_seconds": 0.8},
            }
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"type": "result", "is_error": False, "structured_output": plan}),
                stderr="",
            )

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            assets_dir=ssd_manager.assets_dir,
            cli_runner=claude_runner,
            claude_bin="/usr/local/bin/claude",
        )
        engine = FFmpegEngine(db=db, ssd_manager=ssd_manager, prefer_videotoolbox=True)
        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            auto_analyze=True,
            transcriber=Transcriber(backend=_RideSpeechStub()),
            generate_proxies=False,
            auto_plan=True,
            claude_editor=editor,
            auto_render=True,
            ffmpeg_engine=engine,
            auto_qc=False,
            notifications_enabled=False,
        )

        for p in (c1, c2, c3):
            assert service.handle_incoming_file(
                IncomingFile(filename=p.name, filepath=p, size_bytes=p.stat().st_size, is_stable=True)
            ) == "DAY_001"

        service.submit_daily_note(
            "DAY_001",
            "D-Log M morning start and slow-motion ridge switchback.",
            run_async=False,
            auto_ingest=True,
        )

        job = db.get_job("DAY_001")
        assert job["state"] == JobState.RENDERED

        export_dir = ssd_manager.exports_dir / "DAY_001"
        final_mp4 = export_dir / "FINAL" / "DAY_001_FINAL.mp4"
        preview_mp4 = export_dir / "PREVIEW" / "DAY_001_PREVIEW_1080p.mp4"
        srt_file = export_dir / "CAPTIONS" / "DAY_001.srt"
        thumb_jpg = export_dir / "THUMBNAIL" / "DAY_001_THUMBNAIL.jpg"
        timeline_json = export_dir / "METADATA" / "DAY_001_TIMELINE.json"
        audio_report_json = export_dir / "METADATA" / "DAY_001_audio_mix_report.json"
        desc_txt = export_dir / "METADATA" / "DAY_001_description.txt"
        render_report_json = export_dir / "METADATA" / "DAY_001_render_report.json"

        for f in (final_mp4, preview_mp4, srt_file, thumb_jpg, timeline_json, audio_report_json, desc_txt, render_report_json):
            assert f.exists(), f"Missing rendered artifact: {f}"

        # Probe actual 4K Final MP4
        final_probe = _probe_json(final_mp4)
        v_stream = next(s for s in final_probe["streams"] if s["codec_type"] == "video")
        a_stream = next(s for s in final_probe["streams"] if s["codec_type"] == "audio")
        assert v_stream["codec_name"] == "h264"
        assert int(v_stream["width"]) == 3840
        assert int(v_stream["height"]) == 2160
        assert v_stream.get("color_space") == "bt709"
        assert v_stream.get("color_primaries") == "bt709"
        assert v_stream.get("color_transfer") == "bt709"
        assert a_stream["codec_name"] == "aac"
        assert int(a_stream["sample_rate"]) == 48000
        assert int(a_stream["channels"]) == 2
        assert float(final_probe["format"]["duration"]) >= 3.5

        # Probe 1080p Preview MP4
        preview_probe = _probe_json(preview_mp4)
        pv_stream = next(s for s in preview_probe["streams"] if s["codec_type"] == "video")
        assert int(pv_stream["width"]) == 1920
        assert int(pv_stream["height"]) == 1080
        assert pv_stream.get("color_space") == "bt709"

        # Verify per-clip LUT rule: D-Log M gets LUT, Rec.709 does NOT
        tl_data = json.loads(timeline_json.read_text(encoding="utf-8"))
        assert tl_data["segments"][0]["apply_dlog_m_lut"] is True
        assert tl_data["segments"][1]["apply_dlog_m_lut"] is False
        assert tl_data["segments"][2]["apply_dlog_m_lut"] is False

        # Verify SRT caption & thumbnail JPEG
        assert "Smooth lean through the switchback!" in srt_file.read_text(encoding="utf-8")
        with Image.open(thumb_jpg) as img:
            assert img.size == (3840, 2160)

        # Verify temp working directory cleaned up & originals intact
        assert not (ssd_manager.workspace_dir / "PROXIES" / "DAY_001" / "render_tmp").exists()
        assert (ssd_manager.originals_dir / "DAY_001" / "DAY_001_CLIP_001.MP4").exists()

        # Verify dashboard serves Milestone 6 routes & summary
        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        client = TestClient(app)
        home_html = client.get("/").text
        assert "Rendered Vlog Output" in home_html
        assert "DAY_001_FINAL.mp4" in home_html
        assert client.get("/api/job/DAY_001/render-report").status_code == 200
        assert "Smooth lean through the switchback!" in client.get("/api/job/DAY_001/srt").text
        assert client.get("/api/job/DAY_001/thumbnail").headers["content-type"].startswith("image/jpeg")

    def test_render_failure_sets_failed_render_and_preserves_originals(self, db, ssd_manager):
        base_time = datetime(2026, 11, 26, 8, 0, 0)
        c1 = _make_rec709_clip(
            ssd_manager.incoming_dir / "DJI_20261126080000_0001_D.MP4",
            base_time,
            duration=1.2,
        )

        def claude_runner(cmd):
            plan = {
                "day_id": "DAY_001",
                "story_summary": "Quick morning run.",
                "main_highlight": "Morning corner",
                "opening_hook_style": "quiet_start",
                "target_duration": 1.0,
                "timeline_fps": 30.0,
                "resolution": "1920x1080",
                "source_manifest_version": 1,
                "segment_sequence": [
                    {
                        "source_clip_id": "DAY_001_CLIP_001",
                        "source_order": 1,
                        "start_time": 0.0,
                        "end_time": 1.0,
                        "storytelling_role": "opening",
                        "transition_type": "cut",
                        "playback_speed": 1.0,
                        "audio_treatment": "keep_engine",
                    }
                ],
                "music_selection": {"enabled": False, "style_notes": "Natural sound", "cues": []},
                "subtitle_configuration": {"enabled": False, "burn_in_dialogue": False, "languages": ["en"], "font_size": 36},
                "color_configuration": {"apply_dlog_m_lut": False},
                "title_configuration": {"opening_title": "Day 1", "show_day_badge": False, "display_seconds": 0.0},
                "ending_configuration": {"closing_caption": "", "fade_out_seconds": 0.0},
            }
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"type": "result", "is_error": False, "structured_output": plan}),
                stderr="",
            )

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            assets_dir=ssd_manager.assets_dir,
            cli_runner=claude_runner,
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
            auto_render=False,
            notifications_enabled=False,
        )
        service.handle_incoming_file(
            IncomingFile(filename=c1.name, filepath=c1, size_bytes=c1.stat().st_size, is_stable=True)
        )
        service.submit_daily_note("DAY_001", "Quick test.", run_async=False, auto_ingest=True)
        assert db.get_job("DAY_001")["state"] == JobState.PLAN_READY

        # Simulate disconnected/missing organized clip before rendering
        organized = ssd_manager.originals_dir / "DAY_001" / "DAY_001_CLIP_001.MP4"
        organized.unlink()

        with pytest.raises(RenderError):
            service.run_rendering("DAY_001")

        failed = db.get_job("DAY_001")
        assert failed["state"] == JobState.FAILED_RENDER
        assert failed["retry_count"] == 1

        app = create_app(db=db, ssd_manager=ssd_manager, service=service)
        client = TestClient(app)
        assert "Render 4K &amp; 1080p Export" in client.get("/").text or "Render 4K & 1080p Export" in client.get("/").text
        post_resp = client.post("/job/DAY_001/render", follow_redirects=False)
        assert post_resp.status_code == 303
        import threading
        for t in threading.enumerate():
            if t.name == "render-DAY_001":
                t.join(timeout=5)
