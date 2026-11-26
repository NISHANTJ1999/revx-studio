"""Milestone 3 integration tests with real FFmpeg media, PySceneDetect, OpenCV, and proxies."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytest

from revx.constants import JobState
from revx.media.analyzer import MediaAnalyzer
from revx.media.audio_extractor import extract_wav_for_whisper
from revx.media.ffprobe import probe_file
from revx.media.proxy_generator import generate_proxy
from revx.media.scene_detector import detect_scenes
from revx.media.transcriber import Transcriber
from revx.models import (
    AnalysisSummary,
    DayTranscript,
    IncomingFile,
    MediaCatalog,
    SceneIndex,
    TranscriptSegment,
)
from revx.service import StudioService
from tests.fixtures.generate_media import generate_test_clip


class _StubWhisperBackend:
    """Offline Whisper stub for full pipeline integration tests."""

    def transcribe_wav(self, wav_path: Path, clip_id: str) -> tuple[Optional[str], list[TranscriptSegment]]:
        if clip_id == "VOICE_NOTE":
            return "en", [
                TranscriptSegment(
                    segment_id="VOICE_001",
                    clip_id="VOICE_NOTE",
                    start_time=0.0,
                    end_time=2.0,
                    text="Rode up to the canyon ridge today and hit the misty switchbacks.",
                    language="en",
                    confidence=0.95,
                )
            ]
        if clip_id.endswith("CLIP_002"):
            return "en", [
                TranscriptSegment(
                    segment_id=f"{clip_id}_T001",
                    clip_id=clip_id,
                    start_time=0.2,
                    end_time=1.8,
                    text="These misty switchbacks are unreal!",
                    language="en",
                    confidence=0.93,
                )
            ]
        return "en", []


def _make_two_scene_clip(output: Path) -> Path:
    """Create a 4-second clip with a crisp hard cut at 2s (black -> bright white/testsrc2)."""
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=320x240:d=2:r=30",
            "-f", "lavfi", "-i", "color=c=white:s=320x240:d=2:r=30",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4:sample_rate=48000",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-map", "2:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "48k",
            str(output),
        ],
        capture_output=True,
        timeout=30,
        check=True,
    )
    return output


@pytest.mark.integration
class TestMilestone3LocalMediaIntelligence:
    """End-to-end Milestone 3 verification with real video files."""

    def test_scene_detection_splits_multi_scene_and_chunks_long_shots(self, tmp_path):
        multi = _make_two_scene_clip(tmp_path / "multi_scene.mp4")
        scenes = detect_scenes(multi, clip_id="DAY_001_CLIP_001", duration_seconds=4.0)
        assert len(scenes) >= 2
        assert scenes[0].start_time == 0.0
        assert scenes[-1].end_time <= 4.1

        # Single continuous shot longer than max_chunk_seconds falls back to bounded chunks
        single = generate_test_clip(tmp_path / "long_single.mp4", duration=3.0, resolution="320x240")
        chunked = detect_scenes(
            single,
            clip_id="DAY_001_CLIP_002",
            duration_seconds=3.0,
            max_chunk_seconds=1.2,
        )
        assert len(chunked) >= 2
        assert all(s.is_fallback_chunk for s in chunked)

    def test_audio_extraction_and_proxy_generation(self, tmp_path):
        clip_with_audio = generate_test_clip(tmp_path / "a.mp4", duration=1.5, resolution="1920x1080", has_audio=True)
        clip_silent = generate_test_clip(tmp_path / "s.mp4", duration=1.5, resolution="320x240", has_audio=False)

        wav = extract_wav_for_whisper(clip_with_audio, tmp_path / "a.wav")
        assert wav is not None and wav.exists() and wav.stat().st_size > 44

        no_wav = extract_wav_for_whisper(clip_silent, tmp_path / "s.wav")
        assert no_wav is None

        proxy = generate_proxy(clip_with_audio, tmp_path / "a_proxy.mp4", use_hardware=False)
        assert proxy.exists()
        meta = probe_file(proxy)
        assert meta["width"] <= 1280
        assert meta["height"] <= 720

    def test_full_service_ingestion_and_analysis_pipeline(self, db, ssd_manager):
        """Full M1->M2->M3 flow generates all 7 recommended artifacts and caches idempotently."""
        transcriber = Transcriber(backend=_StubWhisperBackend())
        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            auto_analyze=True,
            transcriber=transcriber,
            generate_proxies=True,
            auto_plan=False,
        )

        incoming = ssd_manager.incoming_dir
        base_time = datetime(2026, 11, 26, 8, 30, 0)
        c1 = generate_test_clip(
            incoming / "DJI_20261126083000_0001_D.MP4",
            duration=1.5,
            resolution="320x240",
            creation_time=base_time,
            color="blue",
        )
        c2 = _make_two_scene_clip(incoming / "DJI_20261126103000_0002_D.MP4")

        for p in (c1, c2):
            day_id = service.handle_incoming_file(
                IncomingFile(filename=p.name, filepath=p, size_bytes=p.stat().st_size, is_stable=True)
            )
            assert day_id == "DAY_001"

        job = service.submit_daily_note(
            "DAY_001",
            "Awesome misty switchbacks on the canyon ridge",
            run_async=False,
            auto_ingest=True,
        )
        assert job["state"] == JobState.ANALYZED

        meta = db.get_job_metadata("DAY_001")
        summary_path = Path(meta["analysis_summary_path"])
        assert summary_path.exists()

        summary = AnalysisSummary.model_validate(json.loads(summary_path.read_text()))
        assert summary.clip_count == 2
        assert summary.scene_count >= 3
        assert summary.frame_count >= 3
        assert summary.speech_segment_count == 1
        assert summary.detected_languages == ["en"]
        assert len(summary.contact_sheets) >= 1

        # Verify all recommended artifacts exist
        for p_str in [
            summary.media_catalog_path,
            summary.scene_index_path,
            summary.transcript_path,
            summary.transcript_srt_path,
            *summary.contact_sheets,
        ]:
            assert Path(p_str).exists(), f"Missing artifact: {p_str}"

        catalog = MediaCatalog.model_validate(json.loads(Path(summary.media_catalog_path).read_text()))
        assert catalog.clip_count == 2
        assert catalog.clips[0].proxy_path and Path(catalog.clips[0].proxy_path).exists()

        scene_index = SceneIndex.model_validate(json.loads(Path(summary.scene_index_path).read_text()))
        assert scene_index.total_scenes == summary.scene_count

        transcript = DayTranscript.model_validate(json.loads(Path(summary.transcript_path).read_text()))
        assert transcript.total_speech_segments == 1
        srt_text = Path(summary.transcript_srt_path).read_text()
        assert "misty switchbacks" in srt_text

        # Idempotent re-analysis reuses cache without recreating
        analyzer = MediaAnalyzer(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            transcriber=transcriber,
        )
        cached = analyzer.analyze_day("DAY_001")
        assert cached.analyzed_at == summary.analyzed_at
