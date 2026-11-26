"""Timeline execution builder (Milestone 5).

Converts a validated EditPlan + immutable SourceManifest + DayTranscript +
05_ASSETS/ into a deterministic, FFmpeg-ready ExecutionTimeline with mapped
subtitle cues, dialogue ducking intervals, crossfade overlaps, and per-clip
D-Log M vs Rec.709 color decisions.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from revx.agent.plan_validator import EditPlanValidator, PlanValidationError
from revx.config.loader import load_all_editorial_configs
from revx.constants import SUPPORTED_AUDIO_ASSET_EXTENSIONS
from revx.models import (
    ColorConfiguration,
    DayTranscript,
    EditPlan,
    EndingConfiguration,
    SourceClip,
    SubtitleConfiguration,
    TitleConfiguration,
)

logger = logging.getLogger("revx.editor.timeline_builder")

DEFAULT_CROSSFADE_SECONDS = 0.5


class ResolvedSegment(BaseModel):
    """Fully resolved source segment ready for FFmpeg rendering."""

    segment_index: int
    source_clip_id: str
    source_order: int
    source_path: Path
    source_in: float
    source_out: float
    playback_speed: float
    source_fps: float
    has_source_audio: bool
    color_profile: str
    apply_dlog_m_lut: bool
    transition_type: str
    transition_duration: float
    audio_treatment: str
    storytelling_role: str
    output_duration: float
    timeline_start: float
    timeline_end: float
    editorial_note: Optional[str] = None


class ResolvedSubtitleCue(BaseModel):
    """Dialogue subtitle mapped into final timeline coordinates."""

    cue_index: int
    start_time: float
    end_time: float
    text: str
    language: str
    clip_id: str


class ResolvedMusicCue(BaseModel):
    """Verified local music track cue mapped to final timeline."""

    track_path: Path
    track_filename: str
    style_tag: str
    start_timeline_seconds: float
    end_timeline_seconds: float
    volume_db: float
    duck_under_dialogue: bool


class ExecutionTimeline(BaseModel):
    """Deterministic FFmpeg execution specification (DAY_NNN_TIMELINE.json)."""

    day_id: str
    story_summary: str
    main_highlight: str
    target_resolution: str
    target_fps: float
    total_duration: float
    lut_path: Optional[Path] = None
    segments: list[ResolvedSegment]
    music_cues: list[ResolvedMusicCue] = Field(default_factory=list)
    subtitle_cues: list[ResolvedSubtitleCue] = Field(default_factory=list)
    speech_intervals: list[tuple[float, float]] = Field(default_factory=list)
    color_configuration: ColorConfiguration
    subtitle_configuration: SubtitleConfiguration
    title_configuration: TitleConfiguration
    ending_configuration: EndingConfiguration


def _merge_intervals(intervals: list[tuple[float, float]], gap_tolerance: float = 0.25) -> list[tuple[float, float]]:
    """Merge overlapping or closely adjacent speech intervals for smooth audio ducking."""
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda x: x[0])
    merged: list[tuple[float, float]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + gap_tolerance:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


class TimelineBuilder:
    """Validates an EditPlan and builds a deterministic ExecutionTimeline."""

    def __init__(self, assets_dir: Optional[Path] = None):
        self.assets_dir = assets_dir
        self.configs = load_all_editorial_configs()

    def _resolve_lut_path(self) -> Optional[Path]:
        if not self.assets_dir:
            return None
        luts_dir = self.assets_dir / "LUTS"
        if not luts_dir.exists():
            return None
        expected_name = self.configs.get("color_profile", {}).get(
            "dji_lut_filename", "DJI_Osmo_Action4_DLogM_to_Rec709.cube"
        )
        preferred = luts_dir / expected_name
        if preferred.exists():
            return preferred
        cubes = sorted(luts_dir.glob("*.cube"))
        return cubes[0] if cubes else None

    def _available_music_map(self) -> dict[str, Path]:
        if not self.assets_dir:
            return {}
        music_dir = self.assets_dir / "MUSIC"
        if not music_dir.exists():
            return {}
        return {
            p.name: p
            for p in music_dir.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_ASSET_EXTENSIONS
        }

    def build(
        self,
        plan: EditPlan,
        source_clips: list[SourceClip],
        transcript: Optional[DayTranscript] = None,
        require_source_files_exist: bool = True,
        save_path: Optional[Path] = None,
    ) -> ExecutionTimeline:
        """Validate EditPlan and compute exact output timeline coordinates."""
        music_map = self._available_music_map()
        validator = EditPlanValidator(
            editing_rules=self.configs.get("editing_rules"),
            camera_profile=self.configs.get("camera_profile"),
        )
        validation = validator.validate(
            plan=plan,
            source_clips=source_clips,
            available_music_files=set(music_map.keys()),
            day_id=plan.day_id,
            require_source_files_exist=require_source_files_exist,
        )
        if not validation.valid:
            raise PlanValidationError("; ".join(validation.errors))

        clip_map = {c.clip_id: c for c in source_clips}
        lut_path = self._resolve_lut_path()
        skip_lut_for_rec709 = bool(
            self.configs.get("color_profile", {}).get("skip_lut_if_already_rec709", True)
        )
        max_xfade = float(
            self.configs.get("editing_rules", {}).get("max_crossfade_duration_seconds", 0.75)
        )

        # Build clip transcript lookup
        tr_by_clip = {c.clip_id: c for c in transcript.clips} if transcript else {}

        resolved_segments: list[ResolvedSegment] = []
        raw_subtitle_cues: list[tuple[float, float, str, str, str]] = []
        raw_speech_intervals: list[tuple[float, float]] = []

        cursor = 0.0
        for idx, seg in enumerate(plan.segment_sequence, start=1):
            clip = clip_map[seg.source_clip_id]
            source_in = round(seg.start_time, 3)
            source_out = round(min(seg.end_time, clip.duration_seconds), 3)
            if source_out <= source_in:
                raise PlanValidationError(
                    f"Segment {idx} resolved to zero/negative duration on {clip.clip_id}"
                )

            out_dur = round((source_out - source_in) / seg.playback_speed, 3)

            # Determine safe transition duration (crossfade overlaps previous segment end)
            trans_dur = 0.0
            if idx > 1 and seg.transition_type in ("crossfade", "dip_to_black"):
                prev_dur = resolved_segments[-1].output_duration
                candidate = min(DEFAULT_CROSSFADE_SECONDS, max_xfade, prev_dur * 0.35, out_dur * 0.35)
                if candidate >= 0.15:
                    trans_dur = round(candidate, 3)
                    if seg.transition_type == "crossfade":
                        cursor = max(0.0, cursor - trans_dur)

            timeline_start = round(cursor, 3)
            timeline_end = round(timeline_start + out_dur, 3)
            cursor = timeline_end

            # Never apply D-Log M LUT to footage already recorded in Rec.709
            if skip_lut_for_rec709 and clip.color_profile == "rec709":
                apply_lut = False
            else:
                apply_lut = bool(
                    plan.color_configuration.apply_dlog_m_lut
                    and clip.color_profile == "d_log_m"
                    and lut_path is not None
                )

            resolved_segments.append(
                ResolvedSegment(
                    segment_index=idx,
                    source_clip_id=clip.clip_id,
                    source_order=clip.source_order,
                    source_path=Path(clip.organized_path),
                    source_in=source_in,
                    source_out=source_out,
                    playback_speed=seg.playback_speed,
                    source_fps=clip.fps,
                    has_source_audio=bool(clip.audio_codec),
                    color_profile=clip.color_profile,
                    apply_dlog_m_lut=apply_lut,
                    transition_type=seg.transition_type,
                    transition_duration=trans_dur,
                    audio_treatment=seg.audio_treatment,
                    storytelling_role=seg.storytelling_role,
                    output_duration=out_dur,
                    timeline_start=timeline_start,
                    timeline_end=timeline_end,
                    editorial_note=seg.editorial_note,
                )
            )

            # Map clip-local speech segments into final timeline coordinates
            clip_tr = tr_by_clip.get(clip.clip_id)
            if clip_tr and clip_tr.segments:
                for tseg in clip_tr.segments:
                    ov_start = max(source_in, tseg.start_time)
                    ov_end = min(source_out, tseg.end_time)
                    if ov_end - ov_start >= 0.15:
                        tl_s = round(timeline_start + (ov_start - source_in) / seg.playback_speed, 3)
                        tl_e = round(timeline_start + (ov_end - source_in) / seg.playback_speed, 3)
                        raw_speech_intervals.append((tl_s, tl_e))
                        if plan.subtitle_configuration.enabled and tseg.text.strip():
                            raw_subtitle_cues.append(
                                (tl_s, tl_e, tseg.text.strip(), tseg.language, clip.clip_id)
                            )

        total_duration = round(cursor, 3)

        subtitle_cues = [
            ResolvedSubtitleCue(
                cue_index=i,
                start_time=s,
                end_time=e,
                text=txt,
                language=lang,
                clip_id=cid,
            )
            for i, (s, e, txt, lang, cid) in enumerate(raw_subtitle_cues, start=1)
        ]

        resolved_music: list[ResolvedMusicCue] = []
        if plan.music_selection.enabled:
            for cue in plan.music_selection.cues:
                track_path = music_map.get(cue.track_filename)
                if track_path:
                    cue_end = min(cue.end_timeline_seconds, total_duration)
                    if cue_end > cue.start_timeline_seconds:
                        resolved_music.append(
                            ResolvedMusicCue(
                                track_path=track_path,
                                track_filename=cue.track_filename,
                                style_tag=cue.style_tag,
                                start_timeline_seconds=round(cue.start_timeline_seconds, 3),
                                end_timeline_seconds=round(cue_end, 3),
                                volume_db=cue.volume_db,
                                duck_under_dialogue=cue.duck_under_dialogue,
                            )
                        )

        timeline = ExecutionTimeline(
            day_id=plan.day_id,
            story_summary=plan.story_summary,
            main_highlight=plan.main_highlight,
            target_resolution=plan.resolution,
            target_fps=plan.timeline_fps,
            total_duration=total_duration,
            lut_path=lut_path,
            segments=resolved_segments,
            music_cues=resolved_music,
            subtitle_cues=subtitle_cues,
            speech_intervals=_merge_intervals(raw_speech_intervals),
            color_configuration=plan.color_configuration,
            subtitle_configuration=plan.subtitle_configuration,
            title_configuration=plan.title_configuration,
            ending_configuration=plan.ending_configuration,
        )

        if save_path is not None:
            save_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = save_path.with_suffix(".json.tmp")
            tmp.write_text(timeline.model_dump_json(indent=2), encoding="utf-8")
            os.replace(tmp, save_path)
            logger.info("Saved execution timeline: %s (%.2fs)", save_path.name, total_duration)

        return timeline
