"""Subtitle SRT output and RGBA title/subtitle overlay plate generator.

Because default Homebrew FFmpeg builds on macOS omit libfreetype (drawtext)
and libass (subtitles), this module renders crisp anti-aliased RGBA PNG overlay
plates via Pillow and composites them cleanly with FFmpeg's `overlay` filter,
while also writing a standalone SRT file.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

from revx.editor.timeline_builder import ExecutionTimeline
from revx.media.transcriber import render_srt

logger = logging.getLogger("revx.editor.subtitles")

_MAC_FONT_CANDIDATES = (
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/SFNS.ttf",
)


class OverlayPlate(BaseModel):
    """A timed transparent RGBA PNG overlay plate for FFmpeg compositing."""

    image_path: Path
    start_time: float
    end_time: float
    kind: str  # "title" | "subtitle" | "closing"


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in _MAC_FONT_CANDIDATES:
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def write_final_srt(timeline: ExecutionTimeline, srt_path: Path) -> Path:
    """Write final timeline-aligned SRT captions without fabricating missing dialogue."""
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    entries = [
        (cue.start_time, cue.end_time, cue.text)
        for cue in timeline.subtitle_cues
    ]
    srt_path.write_text(render_srt(entries), encoding="utf-8")
    logger.info("Wrote final SRT: %s (%d cues)", srt_path.name, len(entries))
    return srt_path


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        bbox = draw.textbbox((0, 0), trial, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _render_title_plate(
    out_path: Path,
    width: int,
    height: int,
    title: str,
    subtitle: Optional[str] = None,
    day_badge: Optional[str] = None,
) -> Path:
    """Render an understated lower-third documentary title plate."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    scale = width / 1920.0
    title_font = _load_font(max(24, int(52 * scale)))
    sub_font = _load_font(max(16, int(28 * scale)))
    badge_font = _load_font(max(14, int(22 * scale)))

    margin_x = int(96 * scale)
    bottom_y = height - int(130 * scale)

    # Subtle gradient backing box
    box_top = bottom_y - int(115 * scale)
    box_right = min(width - margin_x, margin_x + int(920 * scale))
    draw.rounded_rectangle(
        [(margin_x - int(24 * scale), box_top), (box_right, bottom_y + int(36 * scale))],
        radius=max(6, int(12 * scale)),
        fill=(10, 12, 20, 175),
    )

    y_cursor = box_top + int(18 * scale)
    if day_badge:
        draw.text((margin_x, y_cursor), day_badge, font=badge_font, fill=(255, 90, 90, 245))
        y_cursor += int(30 * scale)

    draw.text((margin_x, y_cursor), title, font=title_font, fill=(248, 248, 252, 255))
    y_cursor += int(58 * scale)

    if subtitle:
        draw.text((margin_x, y_cursor), subtitle, font=sub_font, fill=(205, 210, 224, 240))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


def _render_subtitle_plate(
    out_path: Path,
    width: int,
    height: int,
    text: str,
    font_size: int,
) -> Path:
    """Render a crisp bottom-center subtitle plate."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    scale = width / 1920.0
    font = _load_font(max(18, int(font_size * scale)))
    max_text_w = int(width * 0.78)
    lines = _wrap_text(draw, text, font, max_text_w)
    if not lines:
        img.save(out_path, "PNG")
        return out_path

    line_heights = []
    line_widths = []
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        line_widths.append(bbox[2] - bbox[0])
        line_heights.append(bbox[3] - bbox[1])

    pad_x = int(26 * scale)
    pad_y = int(14 * scale)
    line_gap = int(8 * scale)
    block_w = max(line_widths) + pad_x * 2
    block_h = sum(line_heights) + line_gap * max(0, len(lines) - 1) + pad_y * 2

    x0 = (width - block_w) // 2
    y0 = height - int(90 * scale) - block_h
    draw.rounded_rectangle(
        [(x0, y0), (x0 + block_w, y0 + block_h)],
        radius=max(6, int(10 * scale)),
        fill=(10, 10, 16, 195),
    )

    y_cur = y0 + pad_y
    for line, lw, lh in zip(lines, line_widths, line_heights, strict=True):
        tx = (width - lw) // 2
        draw.text((tx, y_cur), line, font=font, fill=(255, 255, 255, 255))
        y_cur += lh + line_gap

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


def render_overlay_plates(
    timeline: ExecutionTimeline,
    work_dir: Path,
    width: int,
    height: int,
) -> list[OverlayPlate]:
    """Generate all opening title, subtitle, and closing overlay plates."""
    plates: list[OverlayPlate] = []
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Opening Title
    t_cfg = timeline.title_configuration
    if t_cfg.display_seconds > 0 and t_cfg.opening_title.strip():
        title_end = min(t_cfg.display_seconds, timeline.total_duration)
        if title_end > 0.2:
            badge = f"REVX NOMAD · {timeline.day_id}" if t_cfg.show_day_badge else None
            p = _render_title_plate(
                out_path=work_dir / "title_opening.png",
                width=width,
                height=height,
                title=t_cfg.opening_title,
                subtitle=t_cfg.opening_subtitle,
                day_badge=badge,
            )
            plates.append(OverlayPlate(image_path=p, start_time=0.0, end_time=round(title_end, 3), kind="title"))

    # 2. Burned-in Subtitles
    s_cfg = timeline.subtitle_configuration
    if s_cfg.enabled and s_cfg.burn_in_dialogue:
        for cue in timeline.subtitle_cues:
            p = _render_subtitle_plate(
                out_path=work_dir / f"sub_{cue.cue_index:04d}.png",
                width=width,
                height=height,
                text=cue.text,
                font_size=s_cfg.font_size,
            )
            plates.append(
                OverlayPlate(
                    image_path=p,
                    start_time=cue.start_time,
                    end_time=cue.end_time,
                    kind="subtitle",
                )
            )

    # 3. Closing Caption
    e_cfg = timeline.ending_configuration
    if e_cfg.closing_caption and timeline.total_duration > 3.0:
        c_end = max(0.5, timeline.total_duration - max(0.3, e_cfg.fade_out_seconds))
        c_start = max(0.0, c_end - 2.5)
        if c_end - c_start >= 0.5:
            p = _render_subtitle_plate(
                out_path=work_dir / "closing_caption.png",
                width=width,
                height=height,
                text=e_cfg.closing_caption,
                font_size=34,
            )
            plates.append(
                OverlayPlate(
                    image_path=p,
                    start_time=round(c_start, 3),
                    end_time=round(c_end, 3),
                    kind="closing",
                )
            )

    return plates
