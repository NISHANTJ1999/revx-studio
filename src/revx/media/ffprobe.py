"""FFprobe metadata extraction and DJI camera filename parsing module.

Extracts video/audio stream properties, bit depth, color tags (D-Log M vs
Rec.709), embedded recording timestamps, and DJI sequential clip metadata.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("revx.media.ffprobe")

# Real DJI Osmo Action / Pocket / Drone patterns:
#   DJI_20261126143022_0001_D.MP4
#   DJI_20261126_143022_0001.MP4
#   DJI_0001.MP4
_DJI_TIMESTAMP_CLIP_RE = re.compile(
    r"^DJI_(\d{8})_?(\d{6})_(\d+)(?:_[A-Z0-9]+)?\.(?:MP4|MOV)$",
    re.IGNORECASE,
)
_TRAILING_4DIG_RE = re.compile(r"(\d{4})(?:_[A-Z]+)?\.(?:MP4|MOV)$", re.IGNORECASE)
_TRAILING_NUM_RE = re.compile(r"_(\d+)(?:_[A-Z]+)?\.(?:MP4|MOV)$", re.IGNORECASE)


class FFprobeError(Exception):
    """Raised when FFprobe fails to process a file."""


def probe_file(filepath: Path) -> dict[str, Any]:
    """Run FFprobe on a video file and return parsed metadata.

    Raises:
        FFprobeError: If FFprobe fails, finds no valid video stream, or returns invalid JSON.
        FileNotFoundError: If the file doesn't exist.
    """
    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {filepath}")

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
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
    """Parse FFprobe JSON output into a structured metadata dict."""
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

    width = int(video_stream.get("width", 0))
    height = int(video_stream.get("height", 0))
    if width <= 0 or height <= 0:
        raise FFprobeError(f"Invalid video dimensions: {width}x{height}")

    duration = float(fmt.get("duration") or video_stream.get("duration") or 0)
    if duration <= 0:
        raise FFprobeError(f"Invalid video duration: {duration}")

    resolution = f"{width}x{height}"
    fps = _parse_fps(
        video_stream.get("avg_frame_rate")
        if video_stream.get("avg_frame_rate") not in (None, "0/0")
        else video_stream.get("r_frame_rate", "30/1")
    )
    if fps <= 0:
        fps = _parse_fps(video_stream.get("r_frame_rate", "30/1"))

    codec = video_stream.get("codec_name", "unknown")
    profile = video_stream.get("profile")
    pix_fmt = video_stream.get("pix_fmt")
    bit_depth = _detect_bit_depth(video_stream, pix_fmt)

    color_space = video_stream.get("color_space")
    color_transfer = video_stream.get("color_transfer")
    color_primaries = video_stream.get("color_primaries")
    color_range = video_stream.get("color_range")

    fmt_tags = fmt.get("tags", {}) or {}
    vid_tags = video_stream.get("tags", {}) or {}
    encoder_tag = fmt_tags.get("encoder") or vid_tags.get("encoder") or ""

    color_profile = _classify_color_profile(
        bit_depth=bit_depth,
        codec=codec,
        color_space=color_space,
        color_transfer=color_transfer,
        color_primaries=color_primaries,
        encoder_tag=encoder_tag,
        fmt_tags=fmt_tags,
    )

    audio_codec = audio_stream.get("codec_name") if audio_stream else None
    audio_sample_rate = (
        int(audio_stream["sample_rate"])
        if audio_stream and audio_stream.get("sample_rate")
        else None
    )
    audio_channels = (
        int(audio_stream["channels"])
        if audio_stream and audio_stream.get("channels") is not None
        else None
    )

    creation_time = _extract_creation_time(fmt, video_stream)

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "resolution": resolution,
        "fps": fps,
        "codec": codec,
        "profile": profile,
        "pix_fmt": pix_fmt,
        "bit_depth": bit_depth,
        "color_space": color_space,
        "color_transfer": color_transfer,
        "color_primaries": color_primaries,
        "color_range": color_range,
        "color_profile": color_profile,
        "encoder_tag": encoder_tag,
        "audio_codec": audio_codec,
        "audio_sample_rate": audio_sample_rate,
        "audio_channels": audio_channels,
        "creation_time": creation_time,
        "bit_rate": int(fmt.get("bit_rate", 0) or 0),
        "format_name": fmt.get("format_name", ""),
        "streams": streams,
    }


def _detect_bit_depth(video_stream: dict, pix_fmt: Optional[str]) -> int:
    """Determine bit depth (8 vs 10) from stream metadata or pixel format."""
    raw_bits = video_stream.get("bits_per_raw_sample")
    if raw_bits is not None:
        try:
            return int(raw_bits)
        except (TypeError, ValueError):
            pass

    if pix_fmt and any(tok in pix_fmt.lower() for tok in ("10le", "10be", "p010", "yuv420p10")):
        return 10
    if pix_fmt and any(tok in pix_fmt.lower() for tok in ("12le", "12be")):
        return 12
    return 8


def _classify_color_profile(
    bit_depth: int,
    codec: str,
    color_space: Optional[str],
    color_transfer: Optional[str],
    color_primaries: Optional[str],
    encoder_tag: str,
    fmt_tags: dict,
) -> str:
    """Classify footage color profile conservatively (d_log_m / rec709 / unknown).

    Never tags standard 8-bit Rec.709 footage as D-Log M.
    """
    tag_blob = " ".join(
        str(v)
        for v in (
            encoder_tag,
            fmt_tags.get("com.apple.proapps.image.colorSpace", ""),
            fmt_tags.get("comment", ""),
        )
    ).lower()

    if "d-log" in tag_blob or "dlog" in tag_blob:
        return "d_log_m"

    # DJI Osmo Action 4 10-bit D-Log M files encode 10-bit HEVC with DJI tags
    # (often missing explicit transfer characteristics or marked bt709 in container)
    if bit_depth >= 10:
        if "dji" in tag_blob:
            return "d_log_m"
        if color_transfer in (None, "", "unknown", "unspecified"):
            return "d_log_m"
        if color_transfer in ("arib-std-b67", "smpte2084"):
            return "hlg_pq"

    if color_transfer == "bt709" or color_primaries == "bt709" or color_space == "bt709":
        return "rec709"

    if bit_depth == 8 and codec in ("h264", "hevc"):
        return "rec709"

    return "unknown"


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
        tags = source.get("tags", {}) or {}
        for key in ["creation_time", "com.apple.quicktime.creationdate", "date"]:
            val = tags.get(key)
            if val:
                parsed = _parse_datetime(str(val))
                if parsed:
                    return parsed
    return None


def _parse_datetime(s: str) -> Optional[datetime.datetime]:
    """Parse various datetime formats from video metadata."""
    for fmt in [
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ]:
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def parse_dji_filename_info(filename: str) -> tuple[Optional[datetime.datetime], Optional[int]]:
    """Extract embedded timestamp and sequential clip number from DJI filenames.

    Supports both:
      - DJI_20261126143022_0001_D.MP4 -> (datetime(2026, 11, 26, 14, 30, 22), 1)
      - DJI_0001.MP4                 -> (None, 1)
    """
    match = _DJI_TIMESTAMP_CLIP_RE.match(filename)
    if match:
        date_part, time_part, clip_str = match.groups()
        try:
            dt = datetime.datetime.strptime(f"{date_part}{time_part}", "%Y%m%d%H%M%S")
        except ValueError:
            dt = None
        return dt, int(clip_str)

    match4 = _TRAILING_4DIG_RE.search(filename)
    if match4:
        return None, int(match4.group(1))

    match_any = _TRAILING_NUM_RE.search(filename)
    if match_any:
        return None, int(match_any.group(1))

    return None, None


def validate_video(filepath: Path) -> bool:
    """Quick validation that a file is a playable, non-corrupt video."""
    try:
        probe_file(filepath)
        return True
    except (FFprobeError, FileNotFoundError):
        return False
