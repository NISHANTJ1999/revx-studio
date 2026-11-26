"""Pydantic models for REVX Studio data structures."""

from __future__ import annotations

import datetime
import re
from enum import Enum
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

_UNSAFE_CHARS_RE = re.compile(r"[/\\`\$\|;&<>]|\.\.")


def _reject_unsafe_identifier(value: str, field_name: str) -> str:
    """Reject arbitrary paths or shell metacharacters in AI-generated fields."""
    if _UNSAFE_CHARS_RE.search(value):
        raise ValueError(f"Unsafe characters or path traversal in {field_name}: {value!r}")
    return value


class SSDStatus(str, Enum):
    """SSD connection status."""

    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    UNKNOWN = "unknown"


class SSDInfo(BaseModel):
    """External SSD volume information."""

    volume_path: Path
    volume_name: str
    volume_uuid: str
    revx_volume_id: Optional[str] = None
    total_bytes: int = 0
    free_bytes: int = 0
    is_verified: bool = False
    is_simulated: bool = False

    @property
    def free_gb(self) -> float:
        return self.free_bytes / (1024**3)

    @property
    def total_gb(self) -> float:
        return self.total_bytes / (1024**3)

    @property
    def used_gb(self) -> float:
        return (self.total_bytes - self.free_bytes) / (1024**3)


class IncomingFile(BaseModel):
    """A video file detected in the incoming directory."""

    filename: str
    filepath: Path
    size_bytes: int
    sha256: Optional[str] = None
    is_stable: bool = False
    is_valid: bool = False
    is_duplicate: bool = False
    duration_seconds: Optional[float] = None
    resolution: Optional[str] = None
    fps: Optional[float] = None
    codec: Optional[str] = None
    audio_codec: Optional[str] = None
    recording_timestamp: Optional[datetime.datetime] = None
    camera_clip_number: Optional[int] = None
    detected_at: datetime.datetime = Field(default_factory=datetime.datetime.now)


class SourceClip(BaseModel):
    """A verified, organized source clip in 02_ORIGINALS."""

    clip_id: str
    day_id: str
    source_order: int
    original_filename: str
    original_path: Path
    organized_path: Path
    sha256: str
    size_bytes: int = 0
    duration_seconds: float
    resolution: str
    width: int = 0
    height: int = 0
    fps: float
    codec: str
    pix_fmt: Optional[str] = None
    bit_depth: int = 8
    color_space: Optional[str] = None
    color_transfer: Optional[str] = None
    color_primaries: Optional[str] = None
    color_profile: str = "unknown"
    audio_codec: Optional[str] = None
    audio_sample_rate: Optional[int] = None
    audio_channels: Optional[int] = None
    recording_timestamp: Optional[datetime.datetime] = None
    camera_clip_number: Optional[int] = None
    order_source: str = "manifest_order"
    ingested_at: datetime.datetime = Field(default_factory=datetime.datetime.now)


class SourceManifest(BaseModel):
    """Immutable chronological manifest for a production day's source footage."""

    manifest_version: int = 1
    day_id: str
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.now)
    source_count: int
    total_duration_seconds: float
    clips: list[SourceClip]


# ── Milestone 3: Media Intelligence Models ────────────────────────


class SceneSegment(BaseModel):
    """A candidate scene or bounded ride chunk within a source clip."""

    scene_id: str
    clip_id: str
    scene_index: int
    start_time: float
    end_time: float
    duration: float
    is_fallback_chunk: bool = False


class SceneIndex(BaseModel):
    """Full scene boundary index for a day."""

    day_id: str
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.now)
    total_scenes: int
    scenes: list[SceneSegment]


class FrameSample(BaseModel):
    """A representative frame extracted and scored for image quality."""

    frame_id: str
    clip_id: str
    scene_id: str
    timestamp_seconds: float
    image_path: str
    sharpness_score: float
    mean_brightness: float
    overexposed_ratio: float
    underexposed_ratio: float
    quality_flag: str = "good"
    is_dense_evidence: bool = False


class ClipQualityReport(BaseModel):
    """Aggregated OpenCV image-quality and exposure signals for a clip."""

    clip_id: str
    sampled_frame_count: int
    avg_sharpness: float
    min_sharpness: float
    avg_brightness: float
    overexposed_fraction: float
    underexposed_fraction: float
    exposure_status: str
    blur_status: str
    usable_score: float


class TranscriptSegment(BaseModel):
    """A timestamped speech segment from local Whisper."""

    segment_id: str
    clip_id: str
    start_time: float
    end_time: float
    text: str
    language: str
    confidence: float = 0.0


class ClipTranscript(BaseModel):
    """Transcription result for a single clip."""

    clip_id: str
    language: Optional[str] = None
    duration_seconds: float = 0.0
    audio_path: Optional[str] = None
    has_speech: bool = False
    segments: list[TranscriptSegment] = Field(default_factory=list)


class DayTranscript(BaseModel):
    """Complete transcription output for a production day."""

    day_id: str
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.now)
    voice_note_text: Optional[str] = None
    voice_note_language: Optional[str] = None
    detected_languages: list[str] = Field(default_factory=list)
    total_speech_segments: int = 0
    clips: list[ClipTranscript] = Field(default_factory=list)


class MediaCatalogClip(BaseModel):
    """Indexed summary entry for one clip in media_catalog.json."""

    clip_id: str
    source_order: int
    original_filename: str
    duration_seconds: float
    resolution: str
    fps: float
    codec: str
    color_profile: str
    bit_depth: int
    recording_timestamp: Optional[str] = None
    proxy_path: Optional[str] = None
    audio_path: Optional[str] = None
    scene_count: int
    frame_count: int
    has_speech: bool
    detected_language: Optional[str] = None
    quality: ClipQualityReport


class MediaCatalog(BaseModel):
    """Compact structured media catalog for a day."""

    day_id: str
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.now)
    source_manifest_version: int = 1
    clip_count: int
    total_duration_seconds: float
    clips: list[MediaCatalogClip]


class AnalysisSummary(BaseModel):
    """Top-level Milestone 3 analysis bundle summary."""

    day_id: str
    analyzed_at: datetime.datetime = Field(default_factory=datetime.datetime.now)
    clip_count: int
    scene_count: int
    frame_count: int
    contact_sheets: list[str]
    speech_segment_count: int
    detected_languages: list[str]
    highlight_uncertain: bool = False
    highlight_candidates: list[dict] = Field(default_factory=list)
    quality_warnings: list[str] = Field(default_factory=list)
    media_catalog_path: str
    scene_index_path: str
    transcript_path: str
    transcript_srt_path: str


# ── Milestone 4: Structured Edit Plan & Editorial Memory Models ───


class EditSegment(BaseModel):
    """One chronological video segment selected for the final edit."""

    source_clip_id: str
    source_order: int = Field(ge=1)
    start_time: float = Field(ge=0.0)
    end_time: float = Field(gt=0.0)
    storytelling_role: Literal[
        "opening",
        "journey",
        "b_roll",
        "dialogue",
        "highlight",
        "reflection",
        "closing",
    ]
    transition_type: Literal["cut", "crossfade", "dip_to_black"] = "cut"
    playback_speed: float = Field(default=1.0, ge=0.4, le=2.0)
    audio_treatment: Literal[
        "keep_dialogue",
        "keep_engine",
        "ambient_low",
        "duck_for_music",
        "mute",
    ] = "keep_engine"
    editorial_note: Optional[str] = None

    @field_validator("source_clip_id")
    @classmethod
    def _validate_clip_id(cls, v: str) -> str:
        return _reject_unsafe_identifier(v, "source_clip_id")

    @model_validator(mode="after")
    def _validate_times(self) -> EditSegment:
        if self.end_time <= self.start_time:
            raise ValueError(
                f"end_time ({self.end_time}) must exceed start_time ({self.start_time})"
            )
        return self


class MusicTrackCue(BaseModel):
    """A placement cue for a licensed local music track."""

    track_filename: str
    style_tag: str = "ambient"
    start_timeline_seconds: float = Field(ge=0.0)
    end_timeline_seconds: float = Field(gt=0.0)
    volume_db: float = Field(default=-18.0, ge=-40.0, le=-3.0)
    duck_under_dialogue: bool = True

    @field_validator("track_filename")
    @classmethod
    def _validate_track_filename(cls, v: str) -> str:
        return _reject_unsafe_identifier(v, "track_filename")

    @model_validator(mode="after")
    def _validate_cue_times(self) -> MusicTrackCue:
        if self.end_timeline_seconds <= self.start_timeline_seconds:
            raise ValueError("Music cue end_timeline_seconds must exceed start_timeline_seconds")
        return self


class MusicSelection(BaseModel):
    """Music configuration for the daily vlog."""

    enabled: bool = False
    style_notes: str = "No music — natural motorcycle and ambient audio"
    cues: list[MusicTrackCue] = Field(default_factory=list)


class SubtitleConfiguration(BaseModel):
    """Subtitle burn-in and SRT configuration."""

    enabled: bool = True
    burn_in_dialogue: bool = True
    languages: list[str] = Field(default_factory=list)
    font_size: int = Field(default=38, ge=18, le=72)


class ColorConfiguration(BaseModel):
    """Conservative Rec.709 grading directives."""

    apply_dlog_m_lut: bool = True
    exposure_bias: float = Field(default=0.0, ge=-0.4, le=0.4)
    contrast: float = Field(default=1.03, ge=0.95, le=1.12)
    saturation: float = Field(default=1.04, ge=0.95, le=1.12)
    shadow_lift: float = Field(default=0.0, ge=-0.08, le=0.08)
    highlight_rolloff: float = Field(default=0.0, ge=-0.1, le=0.05)


class TitleConfiguration(BaseModel):
    """Restrained opening/location title card configuration."""

    opening_title: str = Field(max_length=120)
    opening_subtitle: Optional[str] = Field(default=None, max_length=120)
    show_day_badge: bool = True
    display_seconds: float = Field(default=3.5, ge=0.0, le=6.0)

    @field_validator("opening_title", "opening_subtitle")
    @classmethod
    def _validate_title_text(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            return _reject_unsafe_identifier(v, "title")
        return v


class EndingConfiguration(BaseModel):
    """Closing sequence configuration."""

    closing_caption: Optional[str] = Field(default=None, max_length=120)
    fade_out_seconds: float = Field(default=1.5, ge=0.0, le=4.0)
    next_day_tease: Optional[str] = Field(default=None, max_length=120)


class EditPlan(BaseModel):
    """Structured editorial plan generated by Claude CLI (DAY_NNN_EDIT_PLAN.json)."""

    day_id: str
    story_summary: str
    main_highlight: str
    opening_hook_style: str = "natural_ride_start"
    target_duration: float = Field(gt=0.0)
    timeline_fps: float = Field(default=30.0, ge=23.97, le=60.0)
    resolution: Literal["3840x2160", "1920x1080"] = "3840x2160"
    source_manifest_version: int = 1
    segment_sequence: list[EditSegment] = Field(min_length=1)
    music_selection: MusicSelection = Field(default_factory=MusicSelection)
    subtitle_configuration: SubtitleConfiguration = Field(default_factory=SubtitleConfiguration)
    color_configuration: ColorConfiguration = Field(default_factory=ColorConfiguration)
    title_configuration: TitleConfiguration
    ending_configuration: EndingConfiguration = Field(default_factory=EndingConfiguration)


class EditorialMemory(BaseModel):
    """Summarized persistent editorial memory across 365 days."""

    preferred_pacing: str = "cinematic_measured"
    approved_music_styles: list[str] = Field(default_factory=list)
    preferred_audio_balance: dict[str, float] = Field(
        default_factory=lambda: {"dialogue_lufs": -14.0, "music_db": -18.0}
    )
    color_preferences: dict[str, float] = Field(
        default_factory=lambda: {"contrast": 1.03, "saturation": 1.04}
    )
    previous_hooks: list[dict[str, str]] = Field(default_factory=list)
    repetitive_shot_patterns: list[str] = Field(default_factory=list)
    user_corrections: list[str] = Field(default_factory=list)
    days_planned: int = 0


class DailyJob(BaseModel):
    """A daily production job."""

    day_id: str
    day_number: int
    state: str
    creative_note: Optional[str] = None
    voice_note_path: Optional[Path] = None
    clip_count: int = 0
    total_duration_seconds: float = 0.0
    created_at: datetime.datetime = Field(default_factory=datetime.datetime.now)
    updated_at: datetime.datetime = Field(default_factory=datetime.datetime.now)
    error_message: Optional[str] = None
    retry_count: int = 0
    export_path: Optional[Path] = None


class DashboardState(BaseModel):
    """Current state for the dashboard display."""

    current_day: str = "DAY_001"
    ssd_status: SSDStatus = SSDStatus.UNKNOWN
    ssd_free_gb: float = 0.0
    incoming_file_count: int = 0
    production_state: str = "IDLE"
    progress_message: str = ""
    error_message: Optional[str] = None
    export_path: Optional[str] = None
    recent_jobs: list[DailyJob] = Field(default_factory=list)
