"""Tests for FFprobe metadata extraction."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from revx.media.ffprobe import (
    FFprobeError,
    _parse_datetime,
    _parse_fps,
    probe_file,
    validate_video,
)


class TestFPSParsing:
    """Test FPS string parsing."""

    def test_integer_fps(self):
        assert _parse_fps("30/1") == 30.0

    def test_fractional_fps(self):
        fps = _parse_fps("30000/1001")
        assert abs(fps - 29.97) < 0.01

    def test_simple_float(self):
        assert _parse_fps("24.0") == 24.0

    def test_zero_denominator(self):
        assert _parse_fps("30/0") == 0.0

    def test_invalid_string(self):
        assert _parse_fps("invalid") == 0.0


class TestDatetimeParsing:
    """Test datetime format parsing."""

    def test_iso_z_format(self):
        dt = _parse_datetime("2024-07-15T10:30:00Z")
        assert dt is not None
        assert dt.year == 2024
        assert dt.month == 7
        assert dt.hour == 10

    def test_iso_microseconds_z(self):
        dt = _parse_datetime("2024-07-15T10:30:00.000000Z")
        assert dt is not None

    def test_date_only(self):
        dt = _parse_datetime("2024-07-15")
        assert dt is not None
        assert dt.day == 15

    def test_invalid_datetime(self):
        dt = _parse_datetime("not a date")
        assert dt is None


class TestProbeFile:
    """Test FFprobe on actual files (requires FFmpeg)."""

    def test_nonexistent_file(self):
        with pytest.raises(FileNotFoundError):
            probe_file(Path("/nonexistent/video.mp4"))

    def test_invalid_file(self, tmp_path):
        """A text file should fail FFprobe validation."""
        f = tmp_path / "not_video.mp4"
        f.write_text("this is not a video")
        with pytest.raises(FFprobeError):
            probe_file(f)

    def test_validate_video_invalid(self, tmp_path):
        f = tmp_path / "fake.mp4"
        f.write_text("not a video")
        assert validate_video(f) is False

    @pytest.mark.slow
    def test_probe_synthetic_clip(self, tmp_path):
        """Generate and probe a real synthetic video clip."""
        output = tmp_path / "test.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=2:r=30",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
                "-c:v", "libx264", "-preset", "ultrafast",
                "-c:a", "aac", "-b:a", "64k",
                "-pix_fmt", "yuv420p",
                str(output),
            ],
            capture_output=True, timeout=30,
        )
        assert output.exists()

        metadata = probe_file(output)
        assert metadata["width"] == 320
        assert metadata["height"] == 240
        assert metadata["resolution"] == "320x240"
        assert abs(metadata["fps"] - 30.0) < 0.1
        assert metadata["codec"] == "h264"
        assert metadata["audio_codec"] == "aac"
        assert metadata["duration"] > 1.5
        assert validate_video(output) is True
