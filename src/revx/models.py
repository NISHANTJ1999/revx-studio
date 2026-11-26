"""Pydantic models for REVX Studio data structures."""

from __future__ import annotations

import datetime
from enum import Enum
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field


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
