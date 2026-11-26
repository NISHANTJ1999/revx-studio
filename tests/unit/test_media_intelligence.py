"""Unit tests for Milestone 3 local media intelligence modules."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from revx.media.catalog import score_highlight_candidates
from revx.media.contact_sheet import generate_contact_sheets
from revx.media.frame_extractor import (
    compute_adaptive_scene_budget,
    format_timestamp,
    stamp_frame_overlay,
)
from revx.media.quality_analyzer import analyze_frame_metrics, summarize_clip_quality
from revx.media.transcriber import Transcriber, format_srt_timestamp, render_srt
from revx.models import (
    ClipQualityReport,
    ClipTranscript,
    FrameSample,
    SceneSegment,
    SourceClip,
    TranscriptSegment,
)


def _make_checkerboard(width: int = 320, height: int = 240) -> np.ndarray:
    """Create a high-contrast sharp checkerboard BGR image."""
    img = np.zeros((height, width, 3), dtype=np.uint8)
    block = 20
    for y in range(0, height, block):
        for x in range(0, width, block):
            if ((x // block) + (y // block)) % 2 == 0:
                img[y : y + block, x : x + block] = (200, 200, 200)
            else:
                img[y : y + block, x : x + block] = (40, 40, 40)
    return img


class TestQualityAnalyzer:
    """Test OpenCV sharpness and exposure signal scoring."""

    def test_sharp_balanced_frame(self):
        img = _make_checkerboard()
        m = analyze_frame_metrics(img)
        assert m["sharpness_score"] > 100.0
        assert m["quality_flag"] == "good"

    def test_blurry_frame_flagged(self):
        img = _make_checkerboard()
        blurred = cv2.GaussianBlur(img, (35, 35), 12)
        m = analyze_frame_metrics(blurred)
        assert m["sharpness_score"] < 25.0
        assert m["quality_flag"] == "blurry"

    def test_overexposed_frame_flagged(self):
        bright = np.full((240, 320, 3), 252, dtype=np.uint8)
        # Add minor noise so Laplacian isn't zero before exposure check or verify flag
        bright[0:10, 0:10] = 246
        m = analyze_frame_metrics(bright)
        assert m["overexposed_ratio"] > 0.9

    def test_underexposed_frame_flagged(self):
        dark = np.full((240, 320, 3), 4, dtype=np.uint8)
        m = analyze_frame_metrics(dark)
        assert m["underexposed_ratio"] > 0.9

    def test_summarize_clip_quality(self):
        frames = [
            FrameSample(
                frame_id="F1",
                clip_id="C1",
                scene_id="S1",
                timestamp_seconds=1.0,
                image_path="/tmp/f1.jpg",
                sharpness_score=150.0,
                mean_brightness=120.0,
                overexposed_ratio=0.01,
                underexposed_ratio=0.02,
                quality_flag="good",
            ),
            FrameSample(
                frame_id="F2",
                clip_id="C1",
                scene_id="S2",
                timestamp_seconds=4.0,
                image_path="/tmp/f2.jpg",
                sharpness_score=110.0,
                mean_brightness=115.0,
                overexposed_ratio=0.0,
                underexposed_ratio=0.03,
                quality_flag="good",
            ),
        ]
        report = summarize_clip_quality("C1", frames)
        assert report.blur_status == "sharp"
        assert report.exposure_status == "balanced"
        assert report.usable_score > 0.7


class TestFrameExtractorAndContactSheet:
    """Test adaptive budgeting, overlay stamping, and contact sheet grids."""

    def test_timestamp_formatting_and_budget(self):
        assert format_timestamp(5.5) == "00:05.5"
        assert format_timestamp(3723.4) == "01:02:03.4"
        assert compute_adaptive_scene_budget(500, max_total_frames=96) == 96

    def test_stamp_overlay_shape(self):
        img = _make_checkerboard(640, 360)
        stamped = stamp_frame_overlay(
            img,
            clip_id="DAY_001_CLIP_001",
            scene_id="DAY_001_CLIP_001_S02",
            timestamp_seconds=14.2,
            quality_flag="good",
            target_width=480,
            target_height=270,
        )
        assert stamped.shape == (270, 480, 3)

    def test_generate_multiple_contact_sheets(self, tmp_path):
        img = _make_checkerboard(480, 270)
        frames: list[FrameSample] = []
        for i in range(18):  # > 16 frames -> 2 contact sheets
            p = tmp_path / f"frame_{i:02d}.jpg"
            cv2.imwrite(str(p), img)
            frames.append(
                FrameSample(
                    frame_id=f"F{i:03d}",
                    clip_id="DAY_001_CLIP_001",
                    scene_id="S01",
                    timestamp_seconds=float(i),
                    image_path=str(p),
                    sharpness_score=120.0,
                    mean_brightness=120.0,
                    overexposed_ratio=0.0,
                    underexposed_ratio=0.0,
                )
            )

        sheets = generate_contact_sheets("DAY_001", frames, tmp_path)
        assert len(sheets) == 2
        assert sheets[0].name == "contact_sheet_001.jpg"
        assert sheets[1].name == "contact_sheet_002.jpg"
        loaded = cv2.imread(str(sheets[0]))
        assert loaded is not None
        assert loaded.shape == (48 + 4 * 270, 4 * 480, 3)


class _MockWhisperBackend:
    """Offline multilingual Whisper stub for deterministic tests."""

    def __init__(self, responses: dict[str, tuple[Optional[str], list[TranscriptSegment]]]):
        self.responses = responses

    def transcribe_wav(self, wav_path: Path, clip_id: str):
        return self.responses.get(clip_id, (None, []))


class TestTranscriberAndHighlightScoring:
    """Test SRT formatting, multilingual Whisper orchestration, and highlight scoring."""

    def test_srt_formatting(self):
        assert format_srt_timestamp(0.0) == "00:00:00,000"
        assert format_srt_timestamp(65.25) == "00:01:05,250"
        srt = render_srt([(0.5, 2.0, "Hello pass"), (3.0, 4.5, "  "), (5.0, 7.0, "Summit!")])
        assert "1\n00:00:00,500 --> 00:00:02,000\nHello pass" in srt
        assert "2\n00:00:05,000 --> 00:00:07,000\nSummit!" in srt

    def test_multilingual_and_no_fabrication(self, tmp_path):
        # Create two small valid WAV files via FFmpeg-less dummy WAV header + empty/silent check
        from tests.fixtures.generate_media import generate_test_clip

        clip1 = generate_test_clip(tmp_path / "c1.mp4", duration=1.5, resolution="320x240", has_audio=True)
        clip2 = generate_test_clip(tmp_path / "c2.mp4", duration=1.5, resolution="320x240", has_audio=False)

        backend = _MockWhisperBackend({
            "DAY_001_CLIP_001": (
                "hi",
                [
                    TranscriptSegment(
                        segment_id="DAY_001_CLIP_001_T001",
                        clip_id="DAY_001_CLIP_001",
                        start_time=0.2,
                        end_time=1.1,
                        text="Bahut badhiya pahadi rasta hai",
                        language="hi",
                        confidence=0.92,
                    )
                ],
            ),
        })
        transcriber = Transcriber(backend=backend)
        day_tr, srt = transcriber.transcribe_day_clips(
            day_id="DAY_001",
            clips=[
                {"clip_id": "DAY_001_CLIP_001", "organized_path": str(clip1), "duration_seconds": 1.5},
                {"clip_id": "DAY_001_CLIP_002", "organized_path": str(clip2), "duration_seconds": 1.5},
            ],
            transcript_dir=tmp_path / "tr",
        )
        assert day_tr.detected_languages == ["hi"]
        assert day_tr.total_speech_segments == 1
        assert day_tr.clips[0].has_speech is True
        assert day_tr.clips[1].has_speech is False
        assert day_tr.clips[1].segments == []
        assert "[DAY_001_CLIP_001] Bahut badhiya pahadi rasta hai" in srt

    def test_highlight_uncertainty_detection(self, tmp_path):
        c1 = SourceClip(
            clip_id="DAY_001_CLIP_001",
            day_id="DAY_001",
            source_order=1,
            original_filename="DJI_0001.MP4",
            original_path=tmp_path / "1.mp4",
            organized_path=tmp_path / "1.mp4",
            sha256="h1",
            duration_seconds=10.0,
            resolution="320x240",
            fps=30.0,
            codec="h264",
        )
        c2 = SourceClip(
            clip_id="DAY_001_CLIP_002",
            day_id="DAY_001",
            source_order=2,
            original_filename="DJI_0002.MP4",
            original_path=tmp_path / "2.mp4",
            organized_path=tmp_path / "2.mp4",
            sha256="h2",
            duration_seconds=10.0,
            resolution="320x240",
            fps=30.0,
            codec="h264",
        )
        q = ClipQualityReport(
            clip_id="X",
            sampled_frame_count=2,
            avg_sharpness=100.0,
            min_sharpness=90.0,
            avg_brightness=120.0,
            overexposed_fraction=0.0,
            underexposed_fraction=0.0,
            exposure_status="balanced",
            blur_status="sharp",
            usable_score=0.85,
        )
        scenes = {
            "DAY_001_CLIP_001": [SceneSegment(scene_id="S1", clip_id="DAY_001_CLIP_001", scene_index=1, start_time=0.0, end_time=10.0, duration=10.0)],
            "DAY_001_CLIP_002": [SceneSegment(scene_id="S2", clip_id="DAY_001_CLIP_002", scene_index=1, start_time=0.0, end_time=10.0, duration=10.0)],
        }
        tr = {
            "DAY_001_CLIP_001": ClipTranscript(clip_id="DAY_001_CLIP_001", has_speech=False),
            "DAY_001_CLIP_002": ClipTranscript(clip_id="DAY_001_CLIP_002", has_speech=False),
        }

        # Tied quality with no speech match -> uncertain
        _, uncertain = score_highlight_candidates(
            [c1, c2], scenes, {"DAY_001_CLIP_001": q, "DAY_001_CLIP_002": q}, tr,
            creative_note="Waterfall crossing highlight",
        )
        assert uncertain is True

        # Clear speech keyword match -> certain
        tr["DAY_001_CLIP_002"] = ClipTranscript(
            clip_id="DAY_001_CLIP_002",
            has_speech=True,
            language="en",
            segments=[
                TranscriptSegment(
                    segment_id="T1",
                    clip_id="DAY_001_CLIP_002",
                    start_time=1.0,
                    end_time=4.0,
                    text="Look at this insane waterfall crossing right here",
                    language="en",
                )
            ],
        )
        cands, uncertain2 = score_highlight_candidates(
            [c1, c2], scenes, {"DAY_001_CLIP_001": q, "DAY_001_CLIP_002": q}, tr,
            creative_note="Waterfall crossing highlight",
        )
        assert uncertain2 is False
        assert cands[0]["clip_id"] == "DAY_001_CLIP_002"

    def test_faster_whisper_backend_passes_float32_array(self, tmp_path):
        """FasterWhisperBackend loads 16kHz WAV as float32 numpy array, bypassing PyAV."""
        from types import SimpleNamespace

        from revx.media.audio_extractor import extract_wav_for_whisper
        from revx.media.transcriber import FasterWhisperBackend, load_wav_as_float32
        from tests.fixtures.generate_media import generate_test_clip

        clip = generate_test_clip(tmp_path / "speech.mp4", duration=1.0, resolution="320x240", has_audio=True)
        wav = extract_wav_for_whisper(clip, tmp_path / "speech.wav")
        assert wav is not None
        arr = load_wav_as_float32(wav)
        assert arr.dtype == np.float32
        assert arr.ndim == 1
        assert arr.size > 8000

        captured = {}

        class _FakeWhisperModel:
            def transcribe(self, audio, **kwargs):
                captured["audio"] = audio
                captured["kwargs"] = kwargs
                seg = SimpleNamespace(start=0.1, end=0.8, text=" Test ridge ", avg_logprob=-0.2)
                info = SimpleNamespace(language="en")
                return [seg], info

        backend = FasterWhisperBackend()
        backend._model = _FakeWhisperModel()
        lang, segs = backend.transcribe_wav(wav, "DAY_001_CLIP_001")
        assert isinstance(captured["audio"], np.ndarray)
        assert captured["audio"].dtype == np.float32
        assert captured["kwargs"]["vad_filter"] is True
        assert lang == "en"
        assert len(segs) == 1
        assert segs[0].text == "Test ridge"
