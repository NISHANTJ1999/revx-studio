"""Local multilingual Whisper transcription & SRT timestamp manager.

Uses faster-whisper locally on Apple Silicon with VAD filtering to avoid
hallucinating speech during motorcycle engine or wind noise. Never fabricates
missing dialogue.
"""

from __future__ import annotations

import logging
import math
import wave
from pathlib import Path
from typing import Optional, Protocol

import numpy as np

from revx.constants import DEFAULT_WHISPER_MODEL, WHISPER_CACHE_DIR
from revx.media.audio_extractor import extract_wav_for_whisper
from revx.models import ClipTranscript, DayTranscript, TranscriptSegment

logger = logging.getLogger("revx.media.transcriber")


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds into standard SRT timestamp 'HH:MM:SS,mmm'."""
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def render_srt(entries: list[tuple[float, float, str]]) -> str:
    """Render (start_s, end_s, text) tuples into SRT subtitle content."""
    blocks: list[str] = []
    for start_s, end_s, text in entries:
        clean_text = text.strip()
        if not clean_text:
            continue
        cue_num = len(blocks) + 1
        blocks.append(
            f"{cue_num}\n{format_srt_timestamp(start_s)} --> {format_srt_timestamp(end_s)}\n{clean_text}"
        )
    return ("\n\n".join(blocks) + "\n") if blocks else ""


def load_wav_as_float32(wav_path: Path) -> np.ndarray:
    """Load a 16-bit PCM mono/stereo WAV file as normalized float32 samples.

    Avoids PyAV decode_audio incompatibilities with newer av releases.
    """
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sampwidth != 2:
        raise ValueError(f"Expected 16-bit PCM WAV, got sample width {sampwidth} bytes")

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return samples


class WhisperBackend(Protocol):
    """Protocol for pluggable local Whisper transcription backends."""

    def transcribe_wav(
        self, wav_path: Path, clip_id: str
    ) -> tuple[Optional[str], list[TranscriptSegment]]:
        """Transcribe a 16 kHz mono WAV into (language, segments)."""


class FasterWhisperBackend:
    """Local faster-whisper transcription engine with lazy model loading."""

    def __init__(self, model_size: str = DEFAULT_WHISPER_MODEL):
        self.model_size = model_size
        self._model = None

    def _get_model(self):
        if self._model is None:
            from faster_whisper import WhisperModel

            WHISPER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            logger.info("Loading local faster-whisper model '%s'...", self.model_size)
            self._model = WhisperModel(
                self.model_size,
                device="cpu",
                compute_type="int8",
                download_root=str(WHISPER_CACHE_DIR),
            )
        return self._model

    def transcribe_wav(
        self, wav_path: Path, clip_id: str
    ) -> tuple[Optional[str], list[TranscriptSegment]]:
        """Transcribe WAV using automatic language detection and VAD."""
        model = self._get_model()
        audio_array = load_wav_as_float32(wav_path)
        if audio_array.size == 0:
            return None, []
        raw_segments, info = model.transcribe(
            audio_array,
            vad_filter=True,
            beam_size=5,
        )

        language = getattr(info, "language", None)
        segments: list[TranscriptSegment] = []
        seg_idx = 1
        for seg in raw_segments:
            text = (seg.text or "").strip()
            if not text:
                continue
            avg_logprob = getattr(seg, "avg_logprob", -0.5)
            confidence = round(max(0.0, min(1.0, math.exp(avg_logprob))), 3)
            segments.append(
                TranscriptSegment(
                    segment_id=f"{clip_id}_T{seg_idx:03d}",
                    clip_id=clip_id,
                    start_time=round(float(seg.start), 3),
                    end_time=round(float(seg.end), 3),
                    text=text,
                    language=language or "unknown",
                    confidence=confidence,
                )
            )
            seg_idx += 1

        return language, segments


class Transcriber:
    """Manages audio extraction, multilingual Whisper transcription, and SRT creation."""

    def __init__(self, backend: Optional[WhisperBackend] = None):
        self.backend = backend or FasterWhisperBackend()

    def transcribe_voice_note(
        self, voice_note_path: Optional[Path], work_dir: Path
    ) -> tuple[Optional[str], Optional[str]]:
        """Transcribe user's recorded daily voice note if present."""
        if not voice_note_path or not voice_note_path.exists():
            return None, None

        wav_path = work_dir / "voice_note_16k.wav"
        extracted = extract_wav_for_whisper(voice_note_path, wav_path, check_stream=False)
        if not extracted:
            return None, None

        lang, segments = self.backend.transcribe_wav(extracted, "VOICE_NOTE")
        text = " ".join(s.text for s in segments).strip()
        return (text or None), lang

    def transcribe_day_clips(
        self,
        day_id: str,
        clips: list[dict],
        transcript_dir: Path,
        voice_note_path: Optional[Path] = None,
    ) -> tuple[DayTranscript, str]:
        """Transcribe all clips for a day chronologically and build SRT text.

        Expects each clip dict to have: clip_id, organized_path, duration_seconds.
        """
        transcript_dir.mkdir(parents=True, exist_ok=True)
        voice_text, voice_lang = self.transcribe_voice_note(voice_note_path, transcript_dir)

        clip_transcripts: list[ClipTranscript] = []
        srt_entries: list[tuple[float, float, str]] = []
        detected_languages: list[str] = []
        if voice_lang and voice_lang not in detected_languages:
            detected_languages.append(voice_lang)

        cumulative_offset = 0.0
        total_segments = 0

        for clip in clips:
            clip_id = clip["clip_id"]
            media_path = Path(clip["organized_path"])
            duration = float(clip["duration_seconds"])
            wav_out = transcript_dir / f"{clip_id}.wav"

            extracted = extract_wav_for_whisper(media_path, wav_out, check_stream=True)
            if extracted is None:
                clip_transcripts.append(
                    ClipTranscript(
                        clip_id=clip_id,
                        language=None,
                        duration_seconds=duration,
                        audio_path=None,
                        has_speech=False,
                        segments=[],
                    )
                )
                cumulative_offset += duration
                continue

            lang, segments = self.backend.transcribe_wav(extracted, clip_id)
            has_speech = len(segments) > 0
            if has_speech and lang and lang not in detected_languages:
                detected_languages.append(lang)

            total_segments += len(segments)
            for seg in segments:
                srt_entries.append(
                    (
                        cumulative_offset + seg.start_time,
                        cumulative_offset + seg.end_time,
                        f"[{clip_id}] {seg.text}",
                    )
                )

            clip_transcripts.append(
                ClipTranscript(
                    clip_id=clip_id,
                    language=lang if has_speech else None,
                    duration_seconds=duration,
                    audio_path=str(extracted),
                    has_speech=has_speech,
                    segments=segments,
                )
            )
            cumulative_offset += duration

        day_transcript = DayTranscript(
            day_id=day_id,
            voice_note_text=voice_text,
            voice_note_language=voice_lang,
            detected_languages=detected_languages,
            total_speech_segments=total_segments,
            clips=clip_transcripts,
        )
        srt_content = render_srt(srt_entries)
        return day_transcript, srt_content
