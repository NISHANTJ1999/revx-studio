"""FFprobe metadata extraction module.

Extracts video metadata including duration, resolution, codec,
recording timestamps, and audio information from video files.
"""

from __future__ import annotations

import datetime
import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("revx.media.ffprobe")


class FFprobeError(Exception):
    """Raised when FFprobe fails to process a file."""


def probe_file(filepath: Path) -> dict[str, Any]:
    """Run FFprobe on a video file and return parsed metadata.

    Args:
        filepath: Path to the video file.

    Returns:
        Dict with keys: duration, width, height, resolution, fps,
        codec, audio_codec, creation_time, format_info, streams.

    Raises:
        FFprobeError: If FFprobe fails or returns invalid data.
        FileNotFoundError: If the file doesn't exist.
    """
    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {filepath}")

    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_format", "-show_streams",
                str(filepath),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFprobeError(f"FFprobe timed out on: {filepath}") from exc
    except FileNotFoundError as exc:
        raise FFprobeError("FFprobe not found. Please install FFmpeg.") from exc

    if result.returncode != 0:
        raise FFprobeError(f"FFprobe failed on {filepath}: {result.stderr.strip()}")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise FFprobeError(f"Invalid FFprobe output for {filepath}: {exc}") from exc

    return _parse_probe_data(data)


def _parse_probe_data(data: dict) -> dict[str, Any]:
    """Parse FFprobe JSON output into a clean metadata dict."""
    fmt = data.get("format", {})
    streams = data.get("streams", [])

    video_stream = None
    audio_stream = None
    for s in streams:
        if s.get("codec_type") == "video" and not video_stream:
            video_stream = s
        elif s.get("codec_type") == "audio" and not audio_stream:
            audio_stream = s

    if not video_stream:
        raise FFprobeError("No video stream found")

    duration = float(fmt.get("duration", video_stream.get("duration", 0)))
    width = int(video_stream.get("width", 0))
    height = int(video_stream.get("height", 0))
    resolution = f"{width}x{height}"
    fps = _parse_fps(video_stream.get("r_frame_rate", "30/1"))
    codec = video_stream.get("codec_name", "unknown")
    audio_codec = audio_stream.get("codec_name") if audio_stream else None
    creation_time = _extract_creation_time(fmt, video_stream)

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "resolution": resolution,
        "fps": fps,
        "codec": codec,
        "audio_codec": audio_codec,
        "creation_time": creation_time,
        "bit_rate": int(fmt.get("bit_rate", 0)),
        "format_name": fmt.get("format_name", ""),
        "streams": streams,
    }


def _parse_fps(fps_str: str) -> float:
    """Parse fractional FPS string like '30000/1001'."""
    try:
        if "/" in fps_str:
            num, den = fps_str.split("/")
            den_val = float(den)
            return float(num) / den_val if den_val else 0.0
        return float(fps_str)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _extract_creation_time(fmt: dict, video_stream: dict) -> Optional[datetime.datetime]:
    """Extract creation/recording timestamp from metadata tags."""
    for source in [fmt, video_stream]:
        tags = source.get("tags", {})
        for key in ["creation_time", "com.apple.quicktime.creationdate", "date"]:
            val = tags.get(key)
            if val:
                return _parse_datetime(val)
    return None


def _parse_datetime(s: str) -> Optional[datetime.datetime]:
    """Parse various datetime formats from video metadata."""
    for fmt in [
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ]:
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def validate_video(filepath: Path) -> bool:
    """Quick validation that a file is a playable video.

    Returns:
        True if FFprobe can read it successfully.
    """
    try:
        probe_file(filepath)
        return True
    except (FFprobeError, FileNotFoundError):
        return False
