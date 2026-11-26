"""Local OpenCV image-quality and exposure analysis module.

Evaluates frame sharpness (Laplacian variance), brightness, overexposure,
and underexposure without external API calls.
"""

from __future__ import annotations

import logging
from typing import Any

import cv2
import numpy as np

from revx.models import ClipQualityReport, FrameSample

logger = logging.getLogger("revx.media.quality")

# Conservative thresholds tuned for real-world outdoor action footage
SHARP_THRESHOLD = 80.0
BLURRY_THRESHOLD = 25.0
OVEREXPOSED_PIXEL_VAL = 245
UNDEREXPOSED_PIXEL_VAL = 15
OVEREXPOSED_RATIO_WARN = 0.25
UNDEREXPOSED_RATIO_WARN = 0.35


def analyze_frame_metrics(frame_bgr: np.ndarray) -> dict[str, Any]:
    """Compute sharpness, mean brightness, and clipping metrics on a BGR image."""
    if frame_bgr is None or frame_bgr.size == 0:
        raise ValueError("Empty frame provided for quality analysis")

    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    mean_brightness = float(np.mean(gray))
    total_pixels = float(gray.size)

    overexposed_ratio = float(np.sum(gray >= OVEREXPOSED_PIXEL_VAL)) / total_pixels
    underexposed_ratio = float(np.sum(gray <= UNDEREXPOSED_PIXEL_VAL)) / total_pixels

    if sharpness < BLURRY_THRESHOLD:
        quality_flag = "blurry"
    elif overexposed_ratio >= OVEREXPOSED_RATIO_WARN:
        quality_flag = "overexposed"
    elif underexposed_ratio >= UNDEREXPOSED_RATIO_WARN:
        quality_flag = "underexposed"
    else:
        quality_flag = "good"

    return {
        "sharpness_score": round(sharpness, 2),
        "mean_brightness": round(mean_brightness, 2),
        "overexposed_ratio": round(overexposed_ratio, 4),
        "underexposed_ratio": round(underexposed_ratio, 4),
        "quality_flag": quality_flag,
    }


def summarize_clip_quality(clip_id: str, frames: list[FrameSample]) -> ClipQualityReport:
    """Aggregate frame-level metrics into a per-clip ClipQualityReport."""
    if not frames:
        return ClipQualityReport(
            clip_id=clip_id,
            sampled_frame_count=0,
            avg_sharpness=0.0,
            min_sharpness=0.0,
            avg_brightness=0.0,
            overexposed_fraction=0.0,
            underexposed_fraction=0.0,
            exposure_status="unknown",
            blur_status="unknown",
            usable_score=0.0,
        )

    sharpness_vals = [f.sharpness_score for f in frames]
    brightness_vals = [f.mean_brightness for f in frames]
    over_vals = [f.overexposed_ratio for f in frames]
    under_vals = [f.underexposed_ratio for f in frames]

    avg_sharp = sum(sharpness_vals) / len(sharpness_vals)
    min_sharp = min(sharpness_vals)
    avg_bright = sum(brightness_vals) / len(brightness_vals)
    avg_over = sum(over_vals) / len(over_vals)
    avg_under = sum(under_vals) / len(under_vals)

    if avg_sharp >= SHARP_THRESHOLD:
        blur_status = "sharp"
    elif avg_sharp >= BLURRY_THRESHOLD:
        blur_status = "soft"
    else:
        blur_status = "blurry"

    if avg_over >= OVEREXPOSED_RATIO_WARN and avg_under >= UNDEREXPOSED_RATIO_WARN:
        exposure_status = "mixed"
    elif avg_over >= OVEREXPOSED_RATIO_WARN:
        exposure_status = "overexposed"
    elif avg_under >= UNDEREXPOSED_RATIO_WARN:
        exposure_status = "underexposed"
    else:
        exposure_status = "balanced"

    # Compute a conservative 0..1 usability score
    sharp_component = min(1.0, avg_sharp / 120.0)
    exposure_penalty = min(0.6, avg_over + avg_under)
    good_fraction = sum(1 for f in frames if f.quality_flag == "good") / len(frames)
    usable_score = max(0.0, min(1.0, (0.5 * sharp_component + 0.5 * good_fraction) - 0.3 * exposure_penalty))

    return ClipQualityReport(
        clip_id=clip_id,
        sampled_frame_count=len(frames),
        avg_sharpness=round(avg_sharp, 2),
        min_sharpness=round(min_sharp, 2),
        avg_brightness=round(avg_bright, 2),
        overexposed_fraction=round(avg_over, 4),
        underexposed_fraction=round(avg_under, 4),
        exposure_status=exposure_status,
        blur_status=blur_status,
        usable_score=round(usable_score, 3),
    )
