"""Conservative Rec.709 & DJI Osmo Action 4 D-Log M color grading filters."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from revx.models import ColorConfiguration


def escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape special characters in a path for FFmpeg filter arguments."""
    s = str(path)
    return s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def build_color_filter_chain(
    apply_dlog_m_lut: bool,
    lut_path: Optional[Path],
    color_cfg: ColorConfiguration,
    color_profile_cfg: Optional[dict] = None,
) -> list[str]:
    """Build conservative FFmpeg video color-grading filter expressions.

    Never applies the D-Log M -> Rec.709 LUT to footage already in Rec.709.
    """
    filters: list[str] = []
    bounds = (color_profile_cfg or {}).get("conservative_adjustments", {})

    exp_lo, exp_hi = bounds.get("exposure_bias_range", [-0.4, 0.4])
    con_lo, con_hi = bounds.get("contrast_range", [0.95, 1.12])
    sat_lo, sat_hi = bounds.get("saturation_range", [0.95, 1.12])
    shd_lo, shd_hi = bounds.get("shadow_lift_range", [-0.08, 0.08])
    hgh_lo, hgh_hi = bounds.get("highlight_rolloff_range", [-0.1, 0.05])

    exposure = round(_clamp(color_cfg.exposure_bias, float(exp_lo), float(exp_hi)), 3)
    contrast = round(_clamp(color_cfg.contrast, float(con_lo), float(con_hi)), 3)
    saturation = round(_clamp(color_cfg.saturation, float(sat_lo), float(sat_hi)), 3)
    shadow_lift = round(_clamp(color_cfg.shadow_lift, float(shd_lo), float(shd_hi)), 3)
    highlight_roll = round(_clamp(color_cfg.highlight_rolloff, float(hgh_lo), float(hgh_hi)), 3)

    # 1. Pre-LUT exposure trim (conservative brightness offset)
    if abs(exposure) > 1e-3:
        filters.append(f"eq=brightness={exposure * 0.25:.4f}")

    # 2. Official DJI D-Log M -> Rec.709 3D LUT (strictly only for D-Log M clips)
    if apply_dlog_m_lut and lut_path is not None and lut_path.exists():
        escaped = escape_ffmpeg_filter_path(lut_path)
        filters.append(f"lut3d=file='{escaped}'")

    # 3. Post-LUT conservative contrast & saturation
    if abs(contrast - 1.0) > 1e-3 or abs(saturation - 1.0) > 1e-3:
        filters.append(f"eq=contrast={contrast:.3f}:saturation={saturation:.3f}")

    # 4. Subtle shadows/highlights refinement
    if abs(shadow_lift) > 1e-3 or abs(highlight_roll) > 1e-3:
        filters.append(
            f"colorbalance=rs={shadow_lift:.3f}:gs={shadow_lift:.3f}:bs={shadow_lift:.3f}"
            f":rh={highlight_roll:.3f}:gh={highlight_roll:.3f}:bh={highlight_roll:.3f}"
        )

    return filters


def rec709_output_flags() -> list[str]:
    """FFmpeg output stream flags enforcing consistent Rec.709 VUI & container metadata."""
    return [
        "-color_range",
        "tv",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-bsf:v",
        "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0",
    ]
