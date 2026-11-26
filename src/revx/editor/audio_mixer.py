"""Audio mixing, priority balancing, music ducking, and reporting (Milestone 6)."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Optional

from revx.editor.timeline_builder import ExecutionTimeline, ResolvedMusicCue


def build_atempo_filters(speed: float) -> list[str]:
    """Build chained FFmpeg atempo filters for speeds in [0.4, 2.0]."""
    if abs(speed - 1.0) < 1e-3:
        return []
    filters: list[str] = []
    remaining = float(speed)
    while remaining < 0.5:
        filters.append("atempo=0.5")
        remaining /= 0.5
    while remaining > 2.0:
        filters.append("atempo=2.0")
        remaining /= 2.0
    if abs(remaining - 1.0) >= 1e-3:
        filters.append(f"atempo={remaining:.4f}")
    return filters


def build_segment_audio_filters(treatment: str, speed: float) -> list[str]:
    """Build audio filter chain for one normalized segment.

    Preserves natural motorcycle engine/ambient audio unless explicitly muted.
    """
    filters = build_atempo_filters(speed)

    gain_map = {
        "keep_dialogue": 1.05,
        "keep_engine": 0.85,
        "ambient_low": 0.45,
        "duck_for_music": 0.35,
        "mute": 0.0,
    }
    if treatment == "keep_dialogue":
        filters.append("highpass=f=80")
    gain = gain_map.get(treatment, 0.85)
    if abs(gain - 1.0) >= 1e-3:
        filters.append(f"volume={gain:.3f}")
    return filters


def db_to_linear(db: float) -> float:
    """Convert decibels to linear amplitude multiplier."""
    return math.pow(10.0, db / 20.0)


def build_music_cue_filter_expr(
    cue: ResolvedMusicCue,
    input_label: str,
    output_label: str,
    speech_intervals: list[tuple[float, float]],
    duck_offset_db: float = -12.0,
) -> str:
    """Build FFmpeg filter expression placing one local music cue with dialogue ducking."""
    cue_dur = max(0.2, cue.end_timeline_seconds - cue.start_timeline_seconds)
    base_gain = db_to_linear(cue.volume_db)
    ducked_gain = db_to_linear(cue.volume_db + duck_offset_db)
    delay_ms = int(round(cue.start_timeline_seconds * 1000))

    fade_in = min(1.0, cue_dur * 0.25)
    fade_out = min(1.5, cue_dur * 0.3)
    fade_out_start = max(0.0, cue_dur - fade_out)

    parts = [
        f"atrim=0:{cue_dur:.3f}",
        "asetpts=PTS-STARTPTS",
        "aresample=48000",
        "aformat=sample_fmts=fltp:channel_layouts=stereo",
        f"afade=t=in:st=0:d={fade_in:.3f}",
        f"afade=t=out:st={fade_out_start:.3f}:d={fade_out:.3f}",
        f"adelay={delay_ms}|{delay_ms}",
        f"volume={base_gain:.5f}",
    ]

    if cue.duck_under_dialogue and speech_intervals:
        overlapping = [
            (max(cue.start_timeline_seconds, s), min(cue.end_timeline_seconds, e))
            for s, e in speech_intervals
            if e > cue.start_timeline_seconds and s < cue.end_timeline_seconds
        ]
        if overlapping:
            ratio = ducked_gain / max(base_gain, 1e-6)
            cond = "+".join(f"between(t,{s:.3f},{e:.3f})" for s, e in overlapping)
            parts.append(f"volume={ratio:.4f}:enable='{cond}'")

    return f"[{input_label}]{','.join(parts)}[{output_label}]"


def build_loudnorm_filter(
    target_lufs: float = -14.0,
    target_tp: float = -1.0,
) -> str:
    """Return EBU R128 loudness normalization filter."""
    return f"loudnorm=I={target_lufs:.1f}:TP={target_tp:.1f}:LRA=11"


def write_audio_mix_report(
    timeline: ExecutionTimeline,
    output_path: Path,
    audio_rules: Optional[dict] = None,
) -> dict:
    """Write structured audio-mixing report to 04_EXPORTS/DAY_NNN/METADATA/."""
    rules = audio_rules or {}
    report = {
        "day_id": timeline.day_id,
        "total_duration_seconds": timeline.total_duration,
        "priorities": rules.get(
            "priorities",
            ["spoken_dialogue", "motorcycle_engine_and_ambient", "environmental_sounds", "background_music"],
        ),
        "target_integrated_lufs": float(rules.get("target_integrated_lufs", -14.0)),
        "target_true_peak_db": float(rules.get("target_true_peak_db", -1.0)),
        "natural_audio_preserved_segments": sum(
            1 for s in timeline.segments if s.audio_treatment != "mute"
        ),
        "muted_segments": sum(1 for s in timeline.segments if s.audio_treatment == "mute"),
        "speech_ducking_intervals": [
            {"start": s, "end": e} for s, e in timeline.speech_intervals
        ],
        "music_cues": [
            {
                "track": c.track_filename,
                "start": c.start_timeline_seconds,
                "end": c.end_timeline_seconds,
                "volume_db": c.volume_db,
                "duck_under_dialogue": c.duck_under_dialogue,
            }
            for c in timeline.music_cues
        ],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(tmp, output_path)
    return report
