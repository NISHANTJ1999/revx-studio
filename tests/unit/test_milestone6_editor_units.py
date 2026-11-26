"""Milestone 6 unit tests: color grading, audio mixing, overlay plates, SRT & thumbnail."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import pytest
from PIL import Image
from pydantic import ValidationError

from revx.editor.audio_mixer import (
    build_atempo_filters,
    build_loudnorm_filter,
    build_music_cue_filter_expr,
    build_segment_audio_filters,
    write_audio_mix_report,
)
from revx.editor.color_grading import (
    build_color_filter_chain,
    escape_ffmpeg_filter_path,
    rec709_output_flags,
)
from revx.editor.subtitle_renderer import render_overlay_plates, write_final_srt
from revx.editor.thumbnail_generator import generate_thumbnail
from revx.editor.timeline_builder import (
    ExecutionTimeline,
    ResolvedMusicCue,
    ResolvedSegment,
    ResolvedSubtitleCue,
)
from revx.models import (
    ColorConfiguration,
    EndingConfiguration,
    SubtitleConfiguration,
    TitleConfiguration,
)
from tests.fixtures.generate_media import generate_test_clip


def _sample_timeline(tmp_path: Path, clip_path: Optional[Path] = None) -> ExecutionTimeline:
    vid = clip_path or (tmp_path / "clip.mp4")
    music = tmp_path / "ambient.wav"
    music.write_bytes(b"RIFF")
    return ExecutionTimeline(
        day_id="DAY_001",
        story_summary="Early start into the alpine pass.",
        main_highlight="Ridge crossing above clouds",
        target_resolution="1920x1080",
        target_fps=30.0,
        total_duration=8.0,
        lut_path=tmp_path / "dji.cube",
        segments=[
            ResolvedSegment(
                segment_index=1,
                source_clip_id="DAY_001_CLIP_001",
                source_order=1,
                source_path=vid,
                source_in=0.0,
                source_out=4.0,
                playback_speed=1.0,
                source_fps=30.0,
                has_source_audio=True,
                color_profile="d_log_m",
                apply_dlog_m_lut=True,
                transition_type="cut",
                transition_duration=0.0,
                audio_treatment="keep_engine",
                storytelling_role="opening",
                output_duration=4.0,
                timeline_start=0.0,
                timeline_end=4.0,
            ),
            ResolvedSegment(
                segment_index=2,
                source_clip_id="DAY_001_CLIP_002",
                source_order=2,
                source_path=vid,
                source_in=0.0,
                source_out=4.0,
                playback_speed=1.0,
                source_fps=30.0,
                has_source_audio=True,
                color_profile="rec709",
                apply_dlog_m_lut=False,
                transition_type="crossfade",
                transition_duration=0.5,
                audio_treatment="keep_dialogue",
                storytelling_role="highlight",
                output_duration=4.0,
                timeline_start=3.5,
                timeline_end=7.5,
            ),
        ],
        music_cues=[
            ResolvedMusicCue(
                track_path=music,
                track_filename="ambient.wav",
                style_tag="acoustic",
                start_timeline_seconds=1.0,
                end_timeline_seconds=7.0,
                volume_db=-18.0,
                duck_under_dialogue=True,
            )
        ],
        subtitle_cues=[
            ResolvedSubtitleCue(
                cue_index=1,
                start_time=4.0,
                end_time=6.2,
                text="Clearing the high pass now!",
                language="en",
                clip_id="DAY_001_CLIP_002",
            )
        ],
        speech_intervals=[(4.0, 6.2)],
        color_configuration=ColorConfiguration(apply_dlog_m_lut=True, contrast=1.05, saturation=1.04),
        subtitle_configuration=SubtitleConfiguration(enabled=True, burn_in_dialogue=True, font_size=38),
        title_configuration=TitleConfiguration(opening_title="Alpine Pass", show_day_badge=True, display_seconds=2.5),
        ending_configuration=EndingConfiguration(closing_caption="End of Day 1", fade_out_seconds=1.0),
    )


class TestMilestone6EditorUnits:
    """Deterministic unit verification for color grading, audio mixing, subtitles, and thumbnails."""

    def test_color_grading_skips_lut_for_rec709_and_clamps_bounds(self, tmp_path: Path):
        lut_file = tmp_path / "DJI:Action4'Lut.cube"
        lut_file.write_text("LUT_3D_SIZE 2\n", encoding="utf-8")

        with pytest.raises(ValidationError):
            ColorConfiguration(apply_dlog_m_lut=True, exposure_bias=0.9, contrast=1.5)

        cfg = ColorConfiguration(
            apply_dlog_m_lut=True,
            exposure_bias=0.3,
            contrast=1.10,
            saturation=1.10,
            shadow_lift=0.04,
            highlight_rolloff=-0.05,
        )
        tight_profile = {
            "conservative_adjustments": {
                "exposure_bias_range": [-0.2, 0.2],
                "contrast_range": [0.98, 1.06],
                "saturation_range": [0.98, 1.06],
                "shadow_lift_range": [-0.08, 0.08],
                "highlight_rolloff_range": [-0.1, 0.05],
            }
        }

        dlog_filters = build_color_filter_chain(True, lut_file, cfg, color_profile_cfg=tight_profile)
        assert any("lut3d=file=" in f for f in dlog_filters)
        assert any("brightness=0.0500" in f for f in dlog_filters)  # clamped to +0.2 * 0.25
        assert any("contrast=1.060:saturation=1.060" in f for f in dlog_filters)

        rec709_filters = build_color_filter_chain(False, lut_file, cfg, color_profile_cfg=tight_profile)
        assert not any("lut3d" in f for f in rec709_filters)
        assert "\\:" in escape_ffmpeg_filter_path(lut_file)
        flags = rec709_output_flags()
        assert "bt709" in flags
        assert "-bsf:v" in flags

    def test_audio_mixer_atempo_engine_preservation_and_speech_ducking(self, tmp_path: Path):
        assert build_atempo_filters(1.0) == []
        slow = build_atempo_filters(0.4)
        assert slow == ["atempo=0.5", "atempo=0.8000"]

        engine_filters = build_segment_audio_filters("keep_engine", 0.5)
        assert "atempo=0.5000" in engine_filters
        assert "volume=0.850" in engine_filters

        dlg_filters = build_segment_audio_filters("keep_dialogue", 1.0)
        assert "highpass=f=80" in dlg_filters

        tl = _sample_timeline(tmp_path)
        expr = build_music_cue_filter_expr(
            cue=tl.music_cues[0],
            input_label="2:a",
            output_label="mc0",
            speech_intervals=tl.speech_intervals,
            duck_offset_db=-14.0,
        )
        assert expr.startswith("[2:a]")
        assert expr.endswith("[mc0]")
        assert "adelay=1000|1000" in expr
        assert "between(t,4.000,6.200)" in expr

        loud = build_loudnorm_filter(-14.0, -1.0)
        assert "loudnorm=I=-14.0:TP=-1.0" in loud

        report_path = tmp_path / "audio_mix.json"
        report = write_audio_mix_report(tl, report_path)
        assert report_path.exists()
        loaded = json.loads(report_path.read_text(encoding="utf-8"))
        assert loaded["natural_audio_preserved_segments"] == 2
        assert loaded["muted_segments"] == 0
        assert report["speech_ducking_intervals"] == [{"start": 4.0, "end": 6.2}]

    def test_srt_overlay_plates_and_thumbnail_extraction(self, tmp_path: Path):
        clip = generate_test_clip(
            tmp_path / "source.mp4",
            duration=8.0,
            resolution="640x360",
            color="darkcyan",
        )
        tl = _sample_timeline(tmp_path, clip_path=clip)

        srt_path = tmp_path / "DAY_001.srt"
        write_final_srt(tl, srt_path)
        srt_text = srt_path.read_text(encoding="utf-8")
        assert "Clearing the high pass now!" in srt_text
        assert "00:00:04,000 --> 00:00:06,200" in srt_text

        plates = render_overlay_plates(tl, work_dir=tmp_path / "plates", width=1280, height=720)
        kinds = [p.kind for p in plates]
        assert kinds == ["title", "subtitle", "closing"]
        for plate in plates:
            assert plate.image_path.exists()
            with Image.open(plate.image_path) as img:
                assert img.mode == "RGBA"
                assert img.size == (1280, 720)

        thumb_path = tmp_path / "DAY_001_THUMB.jpg"
        generate_thumbnail(clip, tl, thumb_path, add_badge=True)
        assert thumb_path.exists()
        with Image.open(thumb_path) as thumb:
            assert thumb.mode == "RGB"
            assert thumb.size == (640, 360)
