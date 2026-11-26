"""Lightweight 720p proxy video generator using FFmpeg.

Creates compact proxy clips under 03_WORKSPACE/PROXIES/DAY_NNN/ without
touching originals. Uses VideoToolbox on Apple Silicon when available,
falling back cleanly to libx264.
"""

from __future__ import annotations

import logging
import os
import subprocess
from functools import lru_cache
from pathlib import Path

from revx.constants import PROXY_CRF, PROXY_HEIGHT, PROXY_WIDTH

logger = logging.getLogger("revx.media.proxy")


class ProxyGenerationError(Exception):
    """Raised when FFmpeg proxy generation fails."""


@lru_cache(maxsize=1)
def _supports_videotoolbox() -> bool:
    """Check once whether FFmpeg exposes h264_videotoolbox."""
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res.returncode == 0 and "h264_videotoolbox" in res.stdout
    except Exception:
        return False


def generate_proxy(
    source_path: Path,
    output_proxy: Path,
    width: int = PROXY_WIDTH,
    height: int = PROXY_HEIGHT,
    use_hardware: bool = True,
) -> Path:
    """Generate a compact H.264 proxy MP4 for local preview/inspection.

    Idempotent: skips encoding if output_proxy already exists and is non-empty.
    """
    if not source_path.exists():
        raise FileNotFoundError(f"Source clip not found: {source_path}")

    if output_proxy.exists() and output_proxy.stat().st_size > 0:
        return output_proxy

    output_proxy.parent.mkdir(parents=True, exist_ok=True)
    tmp_proxy = output_proxy.with_name(f".{output_proxy.stem}.tmp.mp4")

    scale_filter = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        "pad=ceil(iw/2)*2:ceil(ih/2)*2"
    )

    encoders_to_try: list[list[str]] = []
    if use_hardware and _supports_videotoolbox():
        encoders_to_try.append(["-c:v", "h264_videotoolbox", "-b:v", "2500k"])
    encoders_to_try.append(["-c:v", "libx264", "-preset", "veryfast", "-crf", str(PROXY_CRF)])

    last_err = ""
    try:
        for vcodec_args in encoders_to_try:
            cmd = [
                "ffmpeg",
                "-y",
                "-i",
                str(source_path),
                "-vf",
                scale_filter,
                *vcodec_args,
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(tmp_proxy),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if res.returncode == 0 and tmp_proxy.exists() and tmp_proxy.stat().st_size > 0:
                os.replace(tmp_proxy, output_proxy)
                logger.info("Generated proxy: %s", output_proxy.name)
                return output_proxy
            last_err = res.stderr.strip()
            tmp_proxy.unlink(missing_ok=True)

        raise ProxyGenerationError(
            f"Proxy generation failed for {source_path.name}: {last_err}"
        )
    except subprocess.TimeoutExpired as exc:
        raise ProxyGenerationError(f"Proxy generation timed out for {source_path.name}") from exc
    finally:
        if tmp_proxy.exists():
            tmp_proxy.unlink(missing_ok=True)
