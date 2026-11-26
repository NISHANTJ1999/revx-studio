"""Adaptive representative frame extractor with timestamp & clip ID burn-in.

Samples scenes adaptively within strict frame budgets, prefers the sharpest
candidate frame near each scene midpoint, stamps clip_id/timestamp/scene_id,
and supports dense sampling only for highlight-uncertain windows.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from revx.constants import (
    FRAME_THUMB_HEIGHT,
    FRAME_THUMB_WIDTH,
    MAX_FRAMES_PER_CLIP,
    MAX_TOTAL_FRAMES_PER_DAY,
)
from revx.media.quality_analyzer import analyze_frame_metrics
from revx.models import FrameSample, SceneSegment

logger = logging.getLogger("revx.media.frame_extractor")


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS.s (or HH:MM:SS.s if >= 1 hour)."""
    seconds = max(0.0, seconds)
    mins, secs = divmod(seconds, 60.0)
    hours, mins = divmod(int(mins), 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:04.1f}"
    return f"{mins:02d}:{secs:04.1f}"


def compute_adaptive_scene_budget(
    total_scenes: int,
    max_total_frames: int = MAX_TOTAL_FRAMES_PER_DAY,
) -> int:
    """Return max representative frames to sample per clip/day adaptively."""
    if total_scenes <= 0:
        return 0
    return min(total_scenes, max_total_frames)


def stamp_frame_overlay(
    frame_bgr: np.ndarray,
    clip_id: str,
    scene_id: str,
    timestamp_seconds: float,
    quality_flag: str,
    target_width: int = FRAME_THUMB_WIDTH,
    target_height: int = FRAME_THUMB_HEIGHT,
) -> np.ndarray:
    """Resize and stamp unique clip ID, scene ID, and timestamp onto a frame."""
    resized = cv2.resize(frame_bgr, (target_width, target_height), interpolation=cv2.INTER_AREA)

    # Bottom dark banner for readable labels
    banner_h = 30
    overlay = resized.copy()
    cv2.rectangle(overlay, (0, target_height - banner_h), (target_width, target_height), (12, 12, 20), -1)
    cv2.addWeighted(overlay, 0.78, resized, 0.22, 0, resized)

    ts_label = format_timestamp(timestamp_seconds)
    short_scene = scene_id.split("_")[-1]
    left_label = f"{clip_id} | {ts_label} | {short_scene}"
    cv2.putText(
        resized,
        left_label,
        (8, target_height - 9),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.44,
        (255, 255, 255),
        1,
        cv2.LINE_AA,
    )

    flag_color = (80, 220, 120) if quality_flag == "good" else (60, 180, 255)
    cv2.putText(
        resized,
        quality_flag.upper(),
        (target_width - 96, target_height - 9),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.4,
        flag_color,
        1,
        cv2.LINE_AA,
    )
    return resized


def _read_best_candidate_frame(
    cap: cv2.VideoCapture,
    fps: float,
    total_frames: int,
    target_time: float,
    window_start: float,
    window_end: float,
) -> tuple[float, Optional[np.ndarray], Optional[dict]]:
    """Sample target_time and +/-0.4s neighbors; return sharpest frame."""
    offsets = (0.0, -0.4, 0.4)
    best_ts = target_time
    best_img: Optional[np.ndarray] = None
    best_metrics: Optional[dict] = None
    best_sharpness = -1.0

    for offset in offsets:
        cand_ts = max(window_start, min(window_end - 0.05, target_time + offset))
        frame_idx = max(0, min(max(0, total_frames - 1), int(round(cand_ts * fps))))
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
        ok, img = cap.read()
        if not ok or img is None:
            continue
        metrics = analyze_frame_metrics(img)
        if metrics["sharpness_score"] > best_sharpness:
            best_sharpness = metrics["sharpness_score"]
            best_ts = cand_ts
            best_img = img
            best_metrics = metrics

    return best_ts, best_img, best_metrics


def extract_representative_frames(
    video_path: Path,
    clip_id: str,
    scenes: list[SceneSegment],
    output_dir: Path,
    max_frames_for_clip: int = MAX_FRAMES_PER_CLIP,
) -> list[FrameSample]:
    """Extract stamped representative frames adaptively for one clip's scenes."""
    output_dir.mkdir(parents=True, exist_ok=True)
    if not scenes:
        return []

    # Subsample evenly across scenes if clip has more scenes than its budget
    selected_scenes = scenes
    if len(scenes) > max_frames_for_clip:
        indices = np.linspace(0, len(scenes) - 1, max_frames_for_clip, dtype=int)
        selected_scenes = [scenes[int(i)] for i in dict.fromkeys(indices)]

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV failed to open video: {video_path}")

    samples: list[FrameSample] = []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        if fps <= 0:
            fps = 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)

        for idx, scene in enumerate(selected_scenes, start=1):
            midpoint = (scene.start_time + scene.end_time) / 2.0
            ts, img, metrics = _read_best_candidate_frame(
                cap=cap,
                fps=fps,
                total_frames=total_frames,
                target_time=midpoint,
                window_start=scene.start_time,
                window_end=scene.end_time,
            )
            if img is None or metrics is None:
                continue

            frame_id = f"{clip_id}_F{idx:03d}"
            out_path = output_dir / f"{frame_id}.jpg"
            stamped = stamp_frame_overlay(
                img,
                clip_id=clip_id,
                scene_id=scene.scene_id,
                timestamp_seconds=ts,
                quality_flag=metrics["quality_flag"],
            )
            cv2.imwrite(str(out_path), stamped, [int(cv2.IMWRITE_JPEG_QUALITY), 88])

            samples.append(
                FrameSample(
                    frame_id=frame_id,
                    clip_id=clip_id,
                    scene_id=scene.scene_id,
                    timestamp_seconds=round(ts, 2),
                    image_path=str(out_path),
                    sharpness_score=metrics["sharpness_score"],
                    mean_brightness=metrics["mean_brightness"],
                    overexposed_ratio=metrics["overexposed_ratio"],
                    underexposed_ratio=metrics["underexposed_ratio"],
                    quality_flag=metrics["quality_flag"],
                    is_dense_evidence=False,
                )
            )
    finally:
        cap.release()

    return samples


def extract_dense_evidence_frames(
    video_path: Path,
    clip_id: str,
    scene_id: str,
    start_time: float,
    end_time: float,
    output_dir: Path,
    sample_count: int = 3,
    start_index: int = 1,
) -> list[FrameSample]:
    """Generate targeted additional evidence frames when highlight selection is uncertain."""
    output_dir.mkdir(parents=True, exist_ok=True)
    duration = max(0.2, end_time - start_time)
    timestamps = [
        start_time + duration * ((i + 1) / (sample_count + 1))
        for i in range(sample_count)
    ]

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []

    samples: list[FrameSample] = []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)

        for offset_idx, ts in enumerate(timestamps):
            frame_idx = max(0, min(max(0, total_frames - 1), int(round(ts * fps))))
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ok, img = cap.read()
            if not ok or img is None:
                continue

            metrics = analyze_frame_metrics(img)
            frame_id = f"{clip_id}_D{start_index + offset_idx:03d}"
            out_path = output_dir / f"{frame_id}.jpg"
            stamped = stamp_frame_overlay(
                img,
                clip_id=clip_id,
                scene_id=f"{scene_id}_DENSE",
                timestamp_seconds=ts,
                quality_flag=metrics["quality_flag"],
            )
            cv2.imwrite(str(out_path), stamped, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            samples.append(
                FrameSample(
                    frame_id=frame_id,
                    clip_id=clip_id,
                    scene_id=scene_id,
                    timestamp_seconds=round(ts, 2),
                    image_path=str(out_path),
                    sharpness_score=metrics["sharpness_score"],
                    mean_brightness=metrics["mean_brightness"],
                    overexposed_ratio=metrics["overexposed_ratio"],
                    underexposed_ratio=metrics["underexposed_ratio"],
                    quality_flag=metrics["quality_flag"],
                    is_dense_evidence=True,
                )
            )
    finally:
        cap.release()

    return samples
