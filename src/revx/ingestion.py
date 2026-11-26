"""Daily footage ingestion pipeline.

Coordinates the complete ingestion flow:
  1. File stability check
  2. FFprobe validation
  3. SHA-256 hash + duplicate detection
  4. Metadata extraction
  5. Chronological sorting
  6. Source manifest creation
  7. File organization into 02_ORIGINALS
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Optional

from revx.constants import SUPPORTED_VIDEO_EXTENSIONS, JobState
from revx.media.ffprobe import FFprobeError, probe_file, validate_video
from revx.models import SourceClip
from revx.storage.database import RevxDatabase
from revx.storage.file_watcher import compute_sha256

logger = logging.getLogger("revx.ingestion")


class IngestionError(Exception):
    """Raised when ingestion fails."""


class IngestionPipeline:
    """Manages the full ingestion pipeline for a production day.

    Takes incoming video files, validates, hashes, sorts chronologically,
    and organizes them into 02_ORIGINALS under the correct DAY_NNN folder.
    """

    def __init__(self, db: RevxDatabase, originals_dir: Path):
        self._db = db
        self._originals_dir = originals_dir

    def ingest_files(
        self,
        incoming_files: list[Path],
        day_id: str,
    ) -> list[SourceClip]:
        """Ingest a batch of incoming video files for a given day.

        Args:
            incoming_files: Paths to video files in 01_INCOMING.
            day_id: The day ID (e.g., 'DAY_001').

        Returns:
            List of SourceClip objects in chronological order.

        Raises:
            IngestionError: If no valid files are found.
        """
        logger.info("Starting ingestion for %s: %d files", day_id, len(incoming_files))
        self._db.update_job_state(day_id, JobState.INGESTING)

        # Step 1: Validate and extract metadata
        validated: list[dict] = []
        for filepath in incoming_files:
            if filepath.suffix not in SUPPORTED_VIDEO_EXTENSIONS:
                logger.warning("Skipping non-video file: %s", filepath.name)
                continue
            try:
                file_info = self._validate_and_extract(filepath, day_id)
                if file_info:
                    validated.append(file_info)
            except Exception as exc:
                logger.error("Failed to process %s: %s", filepath.name, exc)

        if not validated:
            raise IngestionError(f"No valid video files found for {day_id}")

        # Step 2: Sort chronologically
        sorted_clips = self._sort_chronologically(validated)

        # Step 3: Organize into 02_ORIGINALS
        day_dir = self._originals_dir / day_id
        day_dir.mkdir(parents=True, exist_ok=True)

        source_clips: list[SourceClip] = []
        for order, clip_info in enumerate(sorted_clips, start=1):
            clip = self._organize_clip(clip_info, day_id, order, day_dir)
            source_clips.append(clip)

        # Step 4: Update database
        total_duration = sum(c.duration_seconds for c in source_clips)
        self._db.update_job_clips(day_id, len(source_clips), total_duration)
        self._db.update_job_state(day_id, JobState.WAITING_FOR_DAILY_NOTE)

        logger.info(
            "Ingestion complete for %s: %d clips, %.1f seconds total",
            day_id, len(source_clips), total_duration,
        )
        return source_clips

    def _validate_and_extract(self, filepath: Path, day_id: str) -> Optional[dict]:
        """Validate a file and extract its metadata."""
        if not validate_video(filepath):
            logger.warning("Invalid video file: %s", filepath.name)
            return None

        sha256 = compute_sha256(filepath)
        existing_clip = self._db.is_duplicate_hash(sha256)
        if existing_clip:
            logger.warning(
                "Duplicate file detected: %s (matches %s)", filepath.name, existing_clip
            )
            return None

        try:
            metadata = probe_file(filepath)
        except FFprobeError as exc:
            logger.error("FFprobe failed for %s: %s", filepath.name, exc)
            return None

        clip_number = self._extract_clip_number(filepath.name)

        return {
            "filepath": filepath,
            "sha256": sha256,
            "metadata": metadata,
            "clip_number": clip_number,
            "recording_timestamp": metadata.get("creation_time"),
        }

    @staticmethod
    def _extract_clip_number(filename: str) -> Optional[int]:
        """Extract sequential clip number from DJI-style filenames.

        Examples:
            DJI_0001.MP4 → 1
            DJI_20231015_001.MP4 → 1
        """
        match = re.search(r"(\d{4})\.(?:MP4|mov)$", filename, re.IGNORECASE)
        if match:
            return int(match.group(1))
        match = re.search(r"_(\d+)\.(?:MP4|mov)$", filename, re.IGNORECASE)
        if match:
            return int(match.group(1))
        return None

    @staticmethod
    def _sort_chronologically(clips: list[dict]) -> list[dict]:
        """Sort clips in chronological order.

        Priority:
          1. Camera recording timestamp (from embedded metadata).
          2. Camera clip number (from filename).
          3. Original filename (alphabetical fallback).
        """
        def sort_key(clip: dict):
            ts = clip.get("recording_timestamp")
            ts_key = ts.isoformat() if ts else "9999"
            clip_num = clip.get("clip_number")
            num_key = clip_num if clip_num is not None else 999999
            name_key = clip["filepath"].name
            return (ts_key, num_key, name_key)

        return sorted(clips, key=sort_key)

    def _organize_clip(
        self,
        clip_info: dict,
        day_id: str,
        source_order: int,
        day_dir: Path,
    ) -> SourceClip:
        """Copy a clip to 02_ORIGINALS and register in database."""
        filepath: Path = clip_info["filepath"]
        metadata = clip_info["metadata"]

        clip_id = f"{day_id}_CLIP_{source_order:03d}"
        dest_name = f"{clip_id}{filepath.suffix}"
        dest_path = day_dir / dest_name

        # Copy (never move) to originals
        if not dest_path.exists():
            shutil.copy2(filepath, dest_path)
            logger.info("Copied %s → %s", filepath.name, dest_path.name)

        rec_ts = clip_info.get("recording_timestamp")
        rec_ts_str = rec_ts.isoformat() if rec_ts else None

        self._db.add_clip(
            clip_id=clip_id,
            day_id=day_id,
            source_order=source_order,
            original_filename=filepath.name,
            original_path=str(filepath),
            sha256=clip_info["sha256"],
            duration_seconds=metadata["duration"],
            resolution=metadata["resolution"],
            fps=metadata["fps"],
            codec=metadata["codec"],
            audio_codec=metadata.get("audio_codec"),
            recording_timestamp=rec_ts_str,
            camera_clip_number=clip_info.get("clip_number"),
            organized_path=str(dest_path),
        )

        return SourceClip(
            clip_id=clip_id,
            day_id=day_id,
            source_order=source_order,
            original_filename=filepath.name,
            original_path=filepath,
            organized_path=dest_path,
            sha256=clip_info["sha256"],
            duration_seconds=metadata["duration"],
            resolution=metadata["resolution"],
            fps=metadata["fps"],
            codec=metadata["codec"],
            audio_codec=metadata.get("audio_codec"),
            recording_timestamp=rec_ts,
            camera_clip_number=clip_info.get("clip_number"),
        )
