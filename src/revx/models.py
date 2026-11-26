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
    duration_seconds: float
    resolution: str
    fps: float
    codec: str
    audio_codec: Optional[str] = None
    recording_timestamp: Optional[datetime.datetime] = None
    camera_clip_number: Optional[int] = None
    ingested_at: datetime.datetime = Field(default_factory=datetime.datetime.now)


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
