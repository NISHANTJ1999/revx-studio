"""Milestone 5 unit tests: EditPlanValidator and TimelineBuilder."""

from __future__ import annotations

from pathlib import Path

import pytest

from revx.agent.plan_validator import EditPlanValidator, PlanValidationError
from revx.editor.timeline_builder import TimelineBuilder
from revx.models import (
    ClipTranscript,
    DayTranscript,
    EditPlan,
    MusicTrackCue,
    SourceClip,
    TranscriptSegment,
)


def _make_clips(ssd_manager) -> list[SourceClip]:
    orig = ssd_manager.originals_dir / "DAY_001"
    orig.mkdir(parents=True, exist_ok=True)
    p1 = orig / "DAY_001_CLIP_001.MP4"
    p2 = orig / "DAY_001_CLIP_002.MP4"
    p1.write_bytes(b"mp4")
    p2.write_bytes(b"mp4")
    return [
        SourceClip(
            clip_id="DAY_001_CLIP_001",
            day_id="DAY_001",
            source_order=1,
            original_filename="DJI_0001.MP4",
            original_path=ssd_manager.incoming_dir / "DJI_0001.MP4",
            organized_path=p1,
            sha256="h1",
            duration_seconds=20.0,
            resolution="3840x2160",
            fps=30.0,
            codec="hevc",
            color_profile="rec709",
            bit_depth=8,
            audio_codec="aac",
        ),
        SourceClip(
            clip_id="DAY_001_CLIP_002",
            day_id="DAY_001",
            source_order=2,
            original_filename="DJI_0002.MP4",
            original_path=ssd_manager.incoming_dir / "DJI_0002.MP4",
            organized_path=p2,
            sha256="h2",
            duration_seconds=30.0,
            resolution="3840x2160",
            fps=60.0,
            codec="hevc",
            color_profile="d_log_m",
            bit_depth=10,
            audio_codec="aac",
        ),
    ]


def _make_plan(day_id: str = "DAY_001") -> EditPlan:
    return EditPlan.model_validate({
        "day_id": day_id,
        "story_summary": "Morning ride to canyon crest.",
        "main_highlight": "Canyon sweepers",
        "target_duration": 25.0,
        "timeline_fps": 30.0,
        "resolution": "3840x2160",
        "source_manifest_version": 1,
        "segment_sequence": [
            {
                "source_clip_id": "DAY_001_CLIP_001",
                "source_order": 1,
                "start_time": 1.0,
                "end_time": 11.0,
                "storytelling_role": "opening",
                "transition_type": "cut",
                "playback_speed": 1.0,
                "audio_treatment": "keep_dialogue",
            },
            {
                "source_clip_id": "DAY_001_CLIP_002",
                "source_order": 2,
                "start_time": 2.0,
                "end_time": 10.0,
                "storytelling_role": "highlight",
                "transition_type": "crossfade",
                "playback_speed": 0.5,
                "audio_treatment": "keep_engine",
            },
            {
                "source_clip_id": "DAY_001_CLIP_002",
                "source_order": 2,
                "start_time": 15.0,
                "end_time": 22.0,
                "storytelling_role": "closing",
                "transition_type": "dip_to_black",
                "playback_speed": 1.0,
                "audio_treatment": "keep_engine",
            },
        ],
        "music_selection": {"enabled": False, "style_notes": "Natural sound", "cues": []},
        "subtitle_configuration": {"enabled": True, "burn_in_dialogue": True, "languages": ["en"], "font_size": 38},
        "color_configuration": {"apply_dlog_m_lut": True, "exposure_bias": 0.0, "contrast": 1.03, "saturation": 1.04, "shadow_lift": 0.0, "highlight_rolloff": 0.0},
        "title_configuration": {"opening_title": "Canyon Crest", "show_day_badge": True, "display_seconds": 3.5},
        "ending_configuration": {"closing_caption": "Ride safe", "fade_out_seconds": 1.5},
    })


class TestPlanValidatorAndTimelineBuilder:
    """Verify strict chronology, D-Log M selectivity, subtitle mapping, and timeline offsets."""

    def test_rejects_intra_clip_overlap_and_slowmo_warning(self, ssd_manager):
        clips = _make_clips(ssd_manager)
        plan = _make_plan()
        # Overlap second and third segments inside DAY_001_CLIP_002
        plan.segment_sequence[2].start_time = 8.0

        validator = EditPlanValidator()
        res = validator.validate(plan, clips, set(), "DAY_001")
        assert res.valid is False
        assert any("intra-clip timestamp violation" in e for e in res.errors)

        # Request slow-motion on 30fps CLIP_001
        plan2 = _make_plan()
        plan2.segment_sequence[0].playback_speed = 0.5
        res_warn = validator.validate(plan2, clips, set(), "DAY_001", strict_slowmo_fps=False)
        assert res_warn.valid is True
        assert any("slow-motion" in w for w in res_warn.warnings)

        res_strict = validator.validate(plan2, clips, set(), "DAY_001", strict_slowmo_fps=True)
        assert res_strict.valid is False

    def test_timeline_builder_maps_subtitles_crossfade_and_dlog_m(self, ssd_manager):
        clips = _make_clips(ssd_manager)
        lut_file = ssd_manager.assets_dir / "LUTS" / "DJI_Osmo_Action4_DLogM_to_Rec709.cube"
        lut_file.write_text("LUT_3D_SIZE 2\n0 0 0\n1 1 1\n", encoding="utf-8")

        music_file = ssd_manager.assets_dir / "MUSIC" / "ambient_highway.mp3"
        music_file.write_bytes(b"fake-mp3")

        plan = _make_plan()
        plan.music_selection.enabled = True
        plan.music_selection.cues.append(
            MusicTrackCue(
                track_filename="ambient_highway.mp3",
                style_tag="ambient",
                start_timeline_seconds=0.0,
                end_timeline_seconds=20.0,
                volume_db=-18.0,
                duck_under_dialogue=True,
            )
        )

        transcript = DayTranscript(
            day_id="DAY_001",
            clips=[
                ClipTranscript(
                    clip_id="DAY_001_CLIP_001",
                    language="en",
                    duration_seconds=20.0,
                    has_speech=True,
                    segments=[
                        TranscriptSegment(
                            segment_id="T1",
                            clip_id="DAY_001_CLIP_001",
                            start_time=2.5,
                            end_time=6.0,
                            text="Heading out early morning!",
                            language="en",
                        )
                    ],
                ),
                ClipTranscript(
                    clip_id="DAY_001_CLIP_002",
                    language="en",
                    duration_seconds=30.0,
                    has_speech=True,
                    segments=[
                        TranscriptSegment(
                            segment_id="T2",
                            clip_id="DAY_001_CLIP_002",
                            start_time=4.0,
                            end_time=6.0,
                            text="Whoa look at that drop!",
                            language="en",
                        )
                    ],
                ),
            ],
        )

        tl_path = ssd_manager.workspace_dir / "EDIT_PLANS" / "DAY_001_TIMELINE.json"
        builder = TimelineBuilder(assets_dir=ssd_manager.assets_dir)
        timeline = builder.build(
            plan=plan,
            source_clips=clips,
            transcript=transcript,
            require_source_files_exist=True,
            save_path=tl_path,
        )

        assert tl_path.exists()
        assert len(timeline.segments) == 3

        # Segment 1 is Rec.709 -> D-Log M LUT MUST NOT be applied!
        assert timeline.segments[0].apply_dlog_m_lut is False
        assert timeline.segments[0].output_duration == 10.0

        # Segment 2 is D-Log M + 0.5x speed (8s source -> 16s output) + crossfade 0.5s overlap!
        assert timeline.segments[1].apply_dlog_m_lut is True
        assert timeline.segments[1].output_duration == 16.0
        assert timeline.segments[1].timeline_start == 9.5  # 10.0 - 0.5 crossfade

        # Mapped subtitle cues:
        # Cue 1: source 2.5..6.0 inside seg1 (source_in=1.0, tl_start=0.0, 1.0x) -> 1.5..5.0
        assert timeline.subtitle_cues[0].start_time == 1.5
        assert timeline.subtitle_cues[0].end_time == 5.0
        # Cue 2: source 4.0..6.0 inside seg2 (source_in=2.0, tl_start=9.5, 0.5x) -> 9.5 + (2.0/0.5)=13.5 .. 17.5
        assert timeline.subtitle_cues[1].start_time == 13.5
        assert timeline.subtitle_cues[1].end_time == 17.5

        assert len(timeline.speech_intervals) == 2
        assert len(timeline.music_cues) == 1

    def test_timeline_builder_raises_if_source_file_missing(self, ssd_manager):
        clips = _make_clips(ssd_manager)
        Path(clips[1].organized_path).unlink()
        builder = TimelineBuilder(assets_dir=ssd_manager.assets_dir)
        with pytest.raises(PlanValidationError, match="missing on SSD"):
            builder.build(_make_plan(), clips, require_source_files_exist=True)
