"""Contact sheet generator for compact visual storyboards.

Arranges stamped representative frames into 4x4 JPEG sheets
(contact_sheet_001.jpg, contact_sheet_002.jpg, ...) so Claude can review
an entire day's ride chronologically without loading raw video files.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path

import cv2
import numpy as np

from revx.constants import (
    CONTACT_SHEET_COLS,
    CONTACT_SHEET_ROWS,
    FRAME_THUMB_HEIGHT,
    FRAME_THUMB_WIDTH,
)
from revx.models import FrameSample

logger = logging.getLogger("revx.media.contact_sheet")


def generate_contact_sheets(
    day_id: str,
    frames: list[FrameSample],
    output_dir: Path,
    cols: int = CONTACT_SHEET_COLS,
    rows: int = CONTACT_SHEET_ROWS,
    thumb_width: int = FRAME_THUMB_WIDTH,
    thumb_height: int = FRAME_THUMB_HEIGHT,
) -> list[Path]:
    """Assemble stamped representative frames into chronological contact sheets.

    Returns:
        List of generated contact_sheet_NNN.jpg paths.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    if not frames:
        return []

    per_sheet = cols * rows
    total_sheets = math.ceil(len(frames) / per_sheet)
    header_height = 48
    sheet_width = cols * thumb_width
    sheet_height = header_height + rows * thumb_height

    sheet_paths: list[Path] = []
    for sheet_idx in range(total_sheets):
        chunk = frames[sheet_idx * per_sheet : (sheet_idx + 1) * per_sheet]
        canvas = np.full((sheet_height, sheet_width, 3), 18, dtype=np.uint8)

        # Header banner
        cv2.rectangle(canvas, (0, 0), (sheet_width, header_height), (26, 26, 46), -1)
        header_text = (
            f"REVX STUDIO | {day_id} | STORYBOARD {sheet_idx + 1}/{total_sheets} "
            f"| FRAMES {sheet_idx * per_sheet + 1}-{sheet_idx * per_sheet + len(chunk)}"
        )
        cv2.putText(
            canvas,
            header_text,
            (18, 32),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.75,
            (235, 235, 245),
            2,
            cv2.LINE_AA,
        )

        for idx, sample in enumerate(chunk):
            r = idx // cols
            c = idx % cols
            x0 = c * thumb_width
            y0 = header_height + r * thumb_height

            img = cv2.imread(sample.image_path)
            if img is None:
                continue
            resized = cv2.resize(img, (thumb_width, thumb_height), interpolation=cv2.INTER_AREA)
            canvas[y0 : y0 + thumb_height, x0 : x0 + thumb_width] = resized
            # Crisp thin border between cells
            cv2.rectangle(
                canvas,
                (x0, y0),
                (x0 + thumb_width - 1, y0 + thumb_height - 1),
                (45, 45, 65),
                1,
            )

        out_path = output_dir / f"contact_sheet_{sheet_idx + 1:03d}.jpg"
        cv2.imwrite(str(out_path), canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        sheet_paths.append(out_path)
        logger.info("Generated contact sheet: %s (%d frames)", out_path.name, len(chunk))

    return sheet_paths
