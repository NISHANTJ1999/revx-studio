"""Generate synthetic test media files using FFmpeg.

Creates small, valid MP4 files that simulate DJI Osmo Action 4 footage
for testing the ingestion and processing pipeline without real camera footage.
"""

from __future__ import annotations

import logging
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger("revx.tests.fixtures")


def generate_test_clip(
    output_path: Path,
    duration: float = 5.0,
    resolution: str = "1920x1080",
    fps: int = 30,
    clip_number: int = 1,
    creation_time: datetime | None = None,
    has_audio: bool = True,
    color: str = "blue",
) -> Path:
    """Generate a synthetic test video clip using FFmpeg.

    Args:
        output_path: Where to write the MP4 file.
        duration: Duration in seconds.
        resolution: Video resolution (e.g., '1920x1080').
        fps: Frame rate.
        clip_number: Clip number for overlay text.
        creation_time: Embedded creation timestamp.
        has_audio: Whether to include an audio track.
        color: Background color for the test pattern.

    Returns:
        Path to the generated file.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if creation_time is None:
        creation_time = datetime.now()

    if creation_time.tzinfo is not None:
        creation_meta = creation_time.strftime("%Y-%m-%dT%H:%M:%S%z")
    else:
        creation_meta = creation_time.strftime("%Y-%m-%dT%H:%M:%S.000000Z")

    # Build FFmpeg command (use color source without drawtext so standard Homebrew FFmpeg works)
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", f"color=c={color}:s={resolution}:d={duration}:r={fps}",
    ]

    if has_audio:
        cmd.extend([
            "-f", "lavfi",
            "-i", f"sine=frequency=440:duration={duration}:sample_rate=48000",
        ])

    cmd.extend([
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "28",
        "-pix_fmt", "yuv420p",
    ])

    if has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "64k"])

    # Embed creation timestamp
    cmd.extend([
        "-metadata", f"creation_time={creation_meta}",
        "-t", str(duration),
        str(output_path),
    ])

    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg failed: {result.stderr}")

    logger.info("Generated test clip: %s (%.1fs, %s)", output_path.name, duration, resolution)
    return output_path


def generate_day_footage(
    output_dir: Path,
    num_clips: int = 5,
    base_time: datetime | None = None,
    clip_duration: float = 3.0,
) -> list[Path]:
    """Generate a set of chronologically ordered test clips simulating a day's footage.

    Args:
        output_dir: Directory to write clips to.
        num_clips: Number of clips to generate.
        base_time: Starting timestamp for the first clip.
        clip_duration: Duration of each clip in seconds.

    Returns:
        List of paths to generated clips, in chronological order.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    if base_time is None:
        base_time = datetime(2024, 7, 15, 8, 0, 0)  # Morning start

    colors = ["blue", "green", "red", "orange", "purple", "teal", "navy", "maroon"]
    clips: list[Path] = []

    for i in range(num_clips):
        clip_time = base_time + timedelta(minutes=30 * i)
        clip_num = i + 1
        filename = f"DJI_{clip_num:04d}.MP4"
        clip_path = output_dir / filename

        generate_test_clip(
            output_path=clip_path,
            duration=clip_duration,
            resolution="1920x1080",
            fps=30,
            clip_number=clip_num,
            creation_time=clip_time,
            has_audio=True,
            color=colors[i % len(colors)],
        )
        clips.append(clip_path)

    logger.info("Generated %d test clips in %s", num_clips, output_dir)
    return clips
