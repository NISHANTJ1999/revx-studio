"""Thumbnail extraction module for REVX Studio exports (Milestone 6)."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from revx.editor.timeline_builder import ExecutionTimeline

logger = logging.getLogger("revx.editor.thumbnail")

_FONT_CANDIDATES = (
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)


def generate_thumbnail(
    rendered_video: Path,
    timeline: ExecutionTimeline,
    output_jpg: Path,
    add_badge: bool = True,
) -> Path:
    """Extract a crisp thumbnail from the highlight position in the rendered video."""
    if not rendered_video.exists():
        raise FileNotFoundError(f"Rendered video not found: {rendered_video}")

    # Pick highlight segment midpoint, falling back to timeline midpoint
    highlight_segs = [s for s in timeline.segments if s.storytelling_role == "highlight"]
    target_seg = highlight_segs[0] if highlight_segs else timeline.segments[len(timeline.segments) // 2]
    target_ts = max(0.0, min(timeline.total_duration - 0.1, (target_seg.timeline_start + target_seg.timeline_end) / 2.0))

    output_jpg.parent.mkdir(parents=True, exist_ok=True)
    tmp_jpg = output_jpg.with_suffix(".raw.jpg")

    try:
        res = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{target_ts:.3f}",
                "-i",
                str(rendered_video),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(tmp_jpg),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode != 0 or not tmp_jpg.exists():
            raise RuntimeError(f"Thumbnail extraction failed: {res.stderr.strip()}")

        if add_badge:
            _stamp_thumbnail_badge(tmp_jpg, output_jpg, timeline.day_id, timeline.title_configuration.opening_title)
            tmp_jpg.unlink(missing_ok=True)
        else:
            tmp_jpg.replace(output_jpg)

        logger.info("Generated thumbnail: %s (ts=%.2fs)", output_jpg.name, target_ts)
        return output_jpg
    finally:
        if tmp_jpg.exists():
            tmp_jpg.unlink(missing_ok=True)


def _stamp_thumbnail_badge(src_jpg: Path, dest_jpg: Path, day_id: str, title: str) -> None:
    """Add an understated corner title plate to the extracted thumbnail."""
    with Image.open(src_jpg).convert("RGBA") as base:
        w, h = base.size
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        scale = w / 1920.0
        font_lg = _load_font(max(24, int(56 * scale)))
        font_sm = _load_font(max(16, int(24 * scale)))

        margin = int(60 * scale)
        box_h = int(120 * scale)
        draw.rounded_rectangle(
            [(margin - int(20 * scale), h - margin - box_h), (min(w - margin, margin + int(820 * scale)), h - margin)],
            radius=max(6, int(12 * scale)),
            fill=(10, 12, 20, 185),
        )
        draw.text((margin, h - margin - box_h + int(14 * scale)), f"REVX NOMAD · {day_id}", font=font_sm, fill=(255, 85, 85, 255))
        draw.text((margin, h - margin - box_h + int(46 * scale)), title, font=font_lg, fill=(255, 255, 255, 255))

        composed = Image.alpha_composite(base, overlay).convert("RGB")
        composed.save(dest_jpg, "JPEG", quality=92)


def _load_font(size: int):
    for p in _FONT_CANDIDATES:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size=size)
            except OSError:
                continue
    return ImageFont.load_default()
