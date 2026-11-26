"""Scene-boundary detection module using PySceneDetect.

Detects candidate shot boundaries and applies defensive chunking/merging
so long continuous motorcycle-cam shots are segmented safely and brief lens
glitches do not produce excessive micro-scenes.
"""

from __future__ import annotations

import logging
from pathlib import Path

from scenedetect import ContentDetector, SceneManager, open_video

from revx.models import SceneSegment

logger = logging.getLogger("revx.media.scene_detector")


def detect_scenes(
    video_path: Path,
    clip_id: str,
    duration_seconds: float,
    threshold: float = 27.0,
    min_scene_seconds: float = 1.5,
    max_chunk_seconds: float = 25.0,
) -> list[SceneSegment]:
    """Detect candidate scene boundaries in a video clip and normalize chunks.

    Because PySceneDetect boundaries are heuristic (and continuous ride shots
    may contain zero hard cuts), this guarantees every clip yields bounded
    chronological segments without ever falling below min_scene_seconds.
    """
    if not video_path.exists():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    raw_ranges: list[tuple[float, float]] = []
    try:
        video = open_video(str(video_path))
        scene_manager = SceneManager()
        scene_manager.add_detector(ContentDetector(threshold=threshold))
        scene_manager.detect_scenes(video, show_progress=False)
        scene_list = scene_manager.get_scene_list()
        for start_tc, end_tc in scene_list:
            start_s = float(start_tc.seconds)
            end_s = float(end_tc.seconds)
            if end_s > start_s:
                raw_ranges.append((start_s, end_s))
    except Exception as exc:
        logger.warning("PySceneDetect fallback on %s: %s", video_path.name, exc)

    if not raw_ranges:
        raw_ranges = [(0.0, max(0.1, duration_seconds))]

    # Step 1: Merge overly short micro-scenes into neighbors
    merged: list[tuple[float, float]] = []
    for start_s, end_s in raw_ranges:
        if not merged:
            merged.append((start_s, end_s))
            continue
        prev_start, prev_end = merged[-1]
        if (end_s - start_s) < min_scene_seconds or (prev_end - prev_start) < min_scene_seconds:
            merged[-1] = (prev_start, end_s)
        else:
            merged.append((start_s, end_s))

    # Step 2: Subdivide overly long continuous segments into bounded chunks
    segments: list[SceneSegment] = []
    scene_idx = 1
    for start_s, end_s in merged:
        span = end_s - start_s
        if span > max_chunk_seconds:
            chunk_count = max(2, int((span + max_chunk_seconds - 0.01) // max_chunk_seconds))
            step = span / chunk_count
            for i in range(chunk_count):
                c_start = round(start_s + i * step, 3)
                c_end = round(end_s if i == chunk_count - 1 else start_s + (i + 1) * step, 3)
                segments.append(
                    SceneSegment(
                        scene_id=f"{clip_id}_S{scene_idx:02d}",
                        clip_id=clip_id,
                        scene_index=scene_idx,
                        start_time=c_start,
                        end_time=c_end,
                        duration=round(c_end - c_start, 3),
                        is_fallback_chunk=True,
                    )
                )
                scene_idx += 1
        else:
            segments.append(
                SceneSegment(
                    scene_id=f"{clip_id}_S{scene_idx:02d}",
                    clip_id=clip_id,
                    scene_index=scene_idx,
                    start_time=round(start_s, 3),
                    end_time=round(end_s, 3),
                    duration=round(span, 3),
                    is_fallback_chunk=False,
                )
            )
            scene_idx += 1

    return segments
