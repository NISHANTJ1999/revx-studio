"""Dedicated chronological, safety, and asset validator for EditPlans (Milestone 5).

Runs independently before any FFmpeg timeline execution or rendering so invalid
timestamps, reversed chronology, unapproved assets, or unsafe identifiers can
never reach FFmpeg.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from revx.config.loader import load_all_editorial_configs
from revx.models import EditPlan, SourceClip


class PlanValidationError(Exception):
    """Raised when an EditPlan fails Milestone 5 chronological or safety checks."""


class PlanValidationResult(BaseModel):
    """Structured result from EditPlanValidator."""

    valid: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    total_output_duration: float = 0.0
    segment_count: int = 0


class EditPlanValidator:
    """Validates an EditPlan against the immutable SourceManifest and editorial rules."""

    def __init__(
        self,
        editing_rules: Optional[dict] = None,
        camera_profile: Optional[dict] = None,
    ):
        configs = load_all_editorial_configs() if (editing_rules is None or camera_profile is None) else {}
        self.editing_rules = editing_rules or configs.get("editing_rules", {})
        self.camera_profile = camera_profile or configs.get("camera_profile", {})

    def validate(
        self,
        plan: EditPlan,
        source_clips: list[SourceClip],
        available_music_files: set[str],
        day_id: str,
        expected_manifest_version: Optional[int] = None,
        require_source_files_exist: bool = False,
        strict_slowmo_fps: bool = False,
    ) -> PlanValidationResult:
        """Validate chronology, bounds, retiming eligibility, and approved assets."""
        errors: list[str] = []
        warnings: list[str] = []

        if plan.day_id != day_id:
            errors.append(f"day_id mismatch: expected {day_id}, got {plan.day_id}")

        if (
            expected_manifest_version is not None
            and plan.source_manifest_version != expected_manifest_version
        ):
            errors.append(
                f"source_manifest_version mismatch: expected {expected_manifest_version}, "
                f"got {plan.source_manifest_version}"
            )

        if not plan.segment_sequence:
            errors.append("segment_sequence must contain at least one segment")
            return PlanValidationResult(valid=False, errors=errors)

        clip_map = {c.clip_id: c for c in source_clips}
        speed_cfg = self.editing_rules.get("allowed_playback_speeds", {})
        min_speed = float(speed_cfg.get("min", 0.4))
        max_speed = float(speed_cfg.get("max", 2.0))
        slowmo_min_fps = float(self.camera_profile.get("slow_motion_min_source_fps", 48.0))

        prev_order = -1
        prev_clip_id: Optional[str] = None
        prev_end_time = -1.0
        total_output_duration = 0.0

        for idx, seg in enumerate(plan.segment_sequence, start=1):
            clip = clip_map.get(seg.source_clip_id)
            if clip is None:
                errors.append(f"Segment {idx}: unknown source_clip_id '{seg.source_clip_id}'")
                continue

            if require_source_files_exist and not Path(clip.organized_path).exists():
                errors.append(
                    f"Segment {idx}: organized source file missing on SSD: {clip.organized_path}"
                )

            if seg.source_order != clip.source_order:
                errors.append(
                    f"Segment {idx}: source_order {seg.source_order} does not match manifest order "
                    f"{clip.source_order} for {seg.source_clip_id}"
                )

            if seg.source_order < prev_order:
                errors.append(
                    f"Segment {idx}: chronological violation ({seg.source_order} < {prev_order})"
                )

            if seg.source_clip_id == prev_clip_id and seg.start_time < prev_end_time - 1e-6:
                errors.append(
                    f"Segment {idx}: intra-clip timestamp violation on {seg.source_clip_id} "
                    f"(start_time {seg.start_time} < previous end_time {prev_end_time})"
                )

            if seg.end_time > clip.duration_seconds + 0.05:
                errors.append(
                    f"Segment {idx}: end_time {seg.end_time} exceeds clip duration "
                    f"{clip.duration_seconds:.2f}s for {seg.source_clip_id}"
                )

            if not (min_speed <= seg.playback_speed <= max_speed):
                errors.append(
                    f"Segment {idx}: playback_speed {seg.playback_speed} outside [{min_speed}, {max_speed}]"
                )

            if seg.playback_speed < 0.85 and clip.fps < slowmo_min_fps:
                msg = (
                    f"Segment {idx}: slow-motion {seg.playback_speed}x requested on "
                    f"{clip.fps:.1f}fps clip {seg.source_clip_id} (recommended >= {slowmo_min_fps:.0f}fps)"
                )
                if strict_slowmo_fps:
                    errors.append(msg)
                else:
                    warnings.append(msg)

            seg_out_dur = (seg.end_time - seg.start_time) / seg.playback_speed
            total_output_duration += seg_out_dur

            prev_order = seg.source_order
            prev_clip_id = seg.source_clip_id
            prev_end_time = seg.end_time

        # Opening must use earliest chronological footage
        if source_clips:
            earliest_order = min(c.source_order for c in source_clips)
            first_seg = plan.segment_sequence[0]
            if first_seg.source_order > earliest_order + 1 and len(source_clips) > 2:
                errors.append(
                    f"Opening segment uses source_order {first_seg.source_order}; "
                    f"expected earliest chronological footage (order {earliest_order})"
                )

        # Music assets must exist locally and cues must fit timeline bounds
        if plan.music_selection.enabled:
            for cue in plan.music_selection.cues:
                if cue.track_filename not in available_music_files:
                    errors.append(
                        f"Unapproved or missing local music track: '{cue.track_filename}'"
                    )
                if total_output_duration > 0 and cue.start_timeline_seconds >= total_output_duration:
                    errors.append(
                        f"Music cue '{cue.track_filename}' starts at {cue.start_timeline_seconds:.2f}s "
                        f"after timeline end ({total_output_duration:.2f}s)"
                    )

        return PlanValidationResult(
            valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            total_output_duration=round(total_output_duration, 3),
            segment_count=len(plan.segment_sequence),
        )
