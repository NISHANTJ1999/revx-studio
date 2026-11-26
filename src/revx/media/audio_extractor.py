"""Audio extraction module for Whisper speech transcription.

Extracts 16 kHz mono PCM WAV files from video clips and voice-note recordings
using safe FFmpeg subprocess calls. Gracefully handles clips without audio.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Optional

from revx.media.ffprobe import FFprobeError, probe_file

logger = logging.getLogger("revx.media.audio_extractor")


class AudioExtractionError(Exception):
    """Raised when audio extraction fails unexpectedly."""


def extract_wav_for_whisper(
    input_media: Path,
    output_wav: Path,
    check_stream: bool = True,
) -> Optional[Path]:
    """Extract 16 kHz mono WAV audio from a video or audio file.

    Returns:
        Path to extracted WAV, or None if the input media has no audio stream.
    """
    if not input_media.exists():
        raise FileNotFoundError(f"Media file not found: {input_media}")

    if check_stream and input_media.suffix.lower() in {".mp4", ".mov", ".mkv"}:
        try:
            meta = probe_file(input_media)
            if not meta.get("audio_codec"):
                logger.info("No audio stream in %s; skipping extraction", input_media.name)
                return None
        except FFprobeError as exc:
            raise AudioExtractionError(f"Failed to probe {input_media}: {exc}") from exc

    if output_wav.exists() and output_wav.stat().st_size > 44:
        return output_wav

    output_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = output_wav.with_suffix(".tmp.wav")

    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(input_media),
                "-vn",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(tmp_wav),
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            raise AudioExtractionError(
                f"FFmpeg audio extraction failed for {input_media.name}: {result.stderr.strip()}"
            )
        if not tmp_wav.exists() or tmp_wav.stat().st_size <= 44:
            logger.info("Extracted empty audio track from %s", input_media.name)
            tmp_wav.unlink(missing_ok=True)
            return None

        os.replace(tmp_wav, output_wav)
        logger.info("Extracted WAV for Whisper: %s", output_wav.name)
        return output_wav
    except subprocess.TimeoutExpired as exc:
        raise AudioExtractionError(f"FFmpeg timed out extracting audio from {input_media.name}") from exc
    finally:
        if tmp_wav.exists():
            tmp_wav.unlink(missing_ok=True)
