"""Daily footage ingestion pipeline.

Coordinates the complete Milestone 2 ingestion flow:
  1. Video filtering & FFprobe metadata extraction (incl. color profile & bit depth)
  2. SHA-256 hashing & duplicate detection (against DB history and intra-batch)
  3. Non-mtime chronological sorting (embedded timestamp -> DJI filename -> manifest order)
  4. Verified atomic copy into 02_ORIGINALS/DAY_NNN/ (never modifying or deleting sources)
  5. Immutable source_manifest.json creation and SQLite checkpointing
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from revx.constants import (
    SOURCE_MANIFEST_FILENAME,
    SOURCE_MANIFEST_VERSION,
    JobState,
)
from revx.media.ffprobe import FFprobeError, parse_dji_filename_info, probe_file
from revx.models import SourceClip, SourceManifest
from revx.storage.database import RevxDatabase
from revx.storage.file_watcher import compute_sha256, is_supported_video_path

logger = logging.getLogger("revx.ingestion")


class IngestionError(Exception):
    """Raised when ingestion fails."""


def _to_utc_epoch(dt: datetime.datetime) -> float:
    """Convert naive or timezone-aware datetime consistently for chronological sorting."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    return dt.astimezone(datetime.timezone.utc).timestamp()


class IngestionPipeline:
    """Manages full idempotent footage ingestion for a production day."""

    def __init__(
        self,
        db: RevxDatabase,
        originals_dir: Path,
        manifest_dir: Optional[Path] = None,
    ):
        self._db = db
        self._originals_dir = originals_dir
        if manifest_dir is not None:
            self._manifest_dir = manifest_dir
        else:
            ws_analysis = originals_dir.parent / "03_WORKSPACE" / "ANALYSIS"
            self._manifest_dir = ws_analysis if ws_analysis.parent.exists() else originals_dir

    def get_manifest_path(self, day_id: str) -> Path:
        """Return path where the day's immutable source manifest is stored."""
        return self._manifest_dir / f"{day_id}_{SOURCE_MANIFEST_FILENAME}"

    def ingest_files(
        self,
        incoming_files: list[Path],
        day_id: str,
        target_state: Optional[str] = None,
    ) -> list[SourceClip]:
        """Ingest incoming video files for a given day in chronological order.

        Args:
            incoming_files: Paths to video files in 01_INCOMING.
            day_id: Target day ID (e.g., 'DAY_001').
            target_state: Optional explicit state after ingestion. Defaults to
                INGESTED if daily note exists, otherwise WAITING_FOR_DAILY_NOTE.

        Returns:
            List of SourceClip objects sorted chronologically.

        Raises:
            IngestionError: If no valid non-duplicate video files can be ingested.
        """
        day_dir = self._originals_dir / day_id
        manifest_path = self.get_manifest_path(day_id)

        # Idempotency check: if already ingested and manifest exists, return existing clips
        existing_db_clips = self._db.get_clips_for_day(day_id)
        if manifest_path.exists() and existing_db_clips:
            logger.info("Manifest already exists for %s; returning existing %d clips", day_id, len(existing_db_clips))
            return self._clips_from_manifest(manifest_path)

        logger.info("Starting ingestion for %s: %d candidate files", day_id, len(incoming_files))
        self._db.update_job_state(day_id, JobState.INGESTING)

        try:
            validated: list[dict] = []
            batch_hashes: set[str] = set()

            for manifest_idx, filepath in enumerate(incoming_files):
                if not is_supported_video_path(filepath):
                    logger.warning("Skipping unsupported/hidden file: %s", filepath.name)
                    continue

                file_info = self._validate_and_extract(
                    filepath=filepath,
                    day_id=day_id,
                    manifest_index=manifest_idx,
                    batch_hashes=batch_hashes,
                )
                if file_info:
                    batch_hashes.add(file_info["sha256"])
                    validated.append(file_info)

            if not validated:
                raise IngestionError(f"No valid video files found for {day_id}")

            sorted_clips = self._sort_chronologically(validated)

            day_dir.mkdir(parents=True, exist_ok=True)
            source_clips: list[SourceClip] = []
            for order, clip_info in enumerate(sorted_clips, start=1):
                clip = self._organize_clip(clip_info, day_id, order, day_dir)
                source_clips.append(clip)

            total_duration = sum(c.duration_seconds for c in source_clips)
            manifest = SourceManifest(
                manifest_version=SOURCE_MANIFEST_VERSION,
                day_id=day_id,
                source_count=len(source_clips),
                total_duration_seconds=total_duration,
                clips=source_clips,
            )
            self._write_manifest_atomic(manifest_path, manifest)
            manifest_sha256 = compute_sha256(manifest_path)

            self._db.update_job_clips(day_id, len(source_clips), total_duration)
            self._db.update_job_metadata(
                day_id,
                {
                    "manifest_version": SOURCE_MANIFEST_VERSION,
                    "manifest_path": str(manifest_path),
                    "manifest_sha256": manifest_sha256,
                },
            )

            next_state = target_state
            if next_state is None:
                job = self._db.get_job(day_id)
                next_state = (
                    JobState.INGESTED
                    if job and job.get("creative_note")
                    else JobState.WAITING_FOR_DAILY_NOTE
                )

            self._db.update_job_state(day_id, next_state)
            logger.info(
                "Ingestion complete for %s: %d clips, %.1fs total (manifest=%s)",
                day_id,
                len(source_clips),
                total_duration,
                manifest_path.name,
            )
            return source_clips

        except IngestionError as exc:
            self._db.increment_retry(day_id)
            self._db.update_job_state(day_id, JobState.FAILED_INGEST, str(exc))
            raise
        except Exception as exc:
            self._db.increment_retry(day_id)
            self._db.update_job_state(day_id, JobState.FAILED_INGEST, str(exc))
            raise IngestionError(f"Ingestion failed for {day_id}: {exc}") from exc

    def _validate_and_extract(
        self,
        filepath: Path,
        day_id: str,
        manifest_index: int,
        batch_hashes: set[str],
    ) -> Optional[dict]:
        """Validate a video via FFprobe, check duplicates, and extract metadata."""
        try:
            metadata = probe_file(filepath)
        except (FFprobeError, FileNotFoundError) as exc:
            logger.warning("Invalid or unreadable video %s: %s", filepath.name, exc)
            self._db.update_incoming_file_status(str(filepath), "INVALID", day_id=day_id)
            return None

        sha256 = compute_sha256(filepath)
        existing_clip = self._db.is_duplicate_hash(sha256)
        if existing_clip or sha256 in batch_hashes:
            logger.warning(
                "Duplicate file detected: %s (matches %s)",
                filepath.name,
                existing_clip or "intra-batch clip",
            )
            self._db.update_incoming_file_status(
                str(filepath), "DUPLICATE", day_id=day_id, sha256=sha256
            )
            return None

        filename_ts, clip_number = parse_dji_filename_info(filepath.name)
        embedded_ts = metadata.get("creation_time")

        if embedded_ts is not None:
            recording_ts = embedded_ts
            order_source = "embedded_timestamp"
        elif filename_ts is not None:
            recording_ts = filename_ts
            order_source = "filename_timestamp"
        elif clip_number is not None:
            recording_ts = None
            order_source = "camera_clip_number"
        else:
            recording_ts = None
            order_source = "manifest_order"

        return {
            "filepath": filepath,
            "size_bytes": filepath.stat().st_size,
            "sha256": sha256,
            "metadata": metadata,
            "clip_number": clip_number,
            "recording_timestamp": recording_ts,
            "order_source": order_source,
            "manifest_index": manifest_index,
        }

    @staticmethod
    def _extract_clip_number(filename: str) -> Optional[int]:
        """Extract sequential clip number from DJI-style filenames."""
        _, clip_num = parse_dji_filename_info(filename)
        return clip_num

    @staticmethod
    def _sort_chronologically(clips: list[dict]) -> list[dict]:
        """Sort clips chronologically without ever using filesystem modification dates.

        Priority:
          1. Embedded camera recording timestamp (or DJI filename timestamp).
          2. Sequential camera clip number.
          3. Original ingestion manifest order as fallback.
        """
        def sort_key(clip: dict) -> tuple[int, float, int, int]:
            ts: Optional[datetime.datetime] = clip.get("recording_timestamp")
            clip_num: Optional[int] = clip.get("clip_number")
            manifest_idx: int = clip.get("manifest_index", 0)
            num_key = clip_num if clip_num is not None else 999999

            if ts is not None:
                return (0, _to_utc_epoch(ts), num_key, manifest_idx)
            if clip_num is not None:
                return (1, 0.0, clip_num, manifest_idx)
            return (2, 0.0, 999999, manifest_idx)

        return sorted(clips, key=sort_key)

    def _organize_clip(
        self,
        clip_info: dict,
        day_id: str,
        source_order: int,
        day_dir: Path,
    ) -> SourceClip:
        """Verify-copy clip into 02_ORIGINALS/DAY_NNN and register in SQLite."""
        filepath: Path = clip_info["filepath"]
        metadata = clip_info["metadata"]
        source_sha256: str = clip_info["sha256"]

        clip_id = f"{day_id}_CLIP_{source_order:03d}"
        dest_name = f"{clip_id}{filepath.suffix}"
        dest_path = day_dir / dest_name

        # Never overwrite an existing verified original; copy atomically otherwise
        if dest_path.exists():
            if compute_sha256(dest_path) != source_sha256:
                raise IngestionError(
                    f"Existing organized clip {dest_path} does not match incoming SHA-256"
                )
        else:
            tmp_path = day_dir / f".{dest_name}.copying"
            try:
                shutil.copy2(filepath, tmp_path)
                copied_sha = compute_sha256(tmp_path)
                if copied_sha != source_sha256:
                    raise IngestionError(
                        f"Post-copy SHA-256 verification failed for {filepath.name}"
                    )
                os.replace(tmp_path, dest_path)
                logger.info("Verified copy %s → %s", filepath.name, dest_path.name)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

        rec_ts: Optional[datetime.datetime] = clip_info.get("recording_timestamp")
        rec_ts_str = rec_ts.isoformat() if rec_ts else None

        extra_meta = {
            "size_bytes": clip_info["size_bytes"],
            "width": metadata["width"],
            "height": metadata["height"],
            "pix_fmt": metadata.get("pix_fmt"),
            "bit_depth": metadata.get("bit_depth", 8),
            "color_space": metadata.get("color_space"),
            "color_transfer": metadata.get("color_transfer"),
            "color_primaries": metadata.get("color_primaries"),
            "color_profile": metadata.get("color_profile", "unknown"),
            "audio_sample_rate": metadata.get("audio_sample_rate"),
            "audio_channels": metadata.get("audio_channels"),
            "order_source": clip_info["order_source"],
        }

        self._db.add_clip(
            clip_id=clip_id,
            day_id=day_id,
            source_order=source_order,
            original_filename=filepath.name,
            original_path=str(filepath),
            sha256=source_sha256,
            duration_seconds=metadata["duration"],
            resolution=metadata["resolution"],
            fps=metadata["fps"],
            codec=metadata["codec"],
            audio_codec=metadata.get("audio_codec"),
            recording_timestamp=rec_ts_str,
            camera_clip_number=clip_info.get("clip_number"),
            organized_path=str(dest_path),
            metadata=extra_meta,
        )
        self._db.update_incoming_file_status(
            str(filepath), "INGESTED", day_id=day_id, sha256=source_sha256
        )

        return SourceClip(
            clip_id=clip_id,
            day_id=day_id,
            source_order=source_order,
            original_filename=filepath.name,
            original_path=filepath,
            organized_path=dest_path,
            sha256=source_sha256,
            size_bytes=clip_info["size_bytes"],
            duration_seconds=metadata["duration"],
            resolution=metadata["resolution"],
            width=metadata["width"],
            height=metadata["height"],
            fps=metadata["fps"],
            codec=metadata["codec"],
            pix_fmt=metadata.get("pix_fmt"),
            bit_depth=metadata.get("bit_depth", 8),
            color_space=metadata.get("color_space"),
            color_transfer=metadata.get("color_transfer"),
            color_primaries=metadata.get("color_primaries"),
            color_profile=metadata.get("color_profile", "unknown"),
            audio_codec=metadata.get("audio_codec"),
            audio_sample_rate=metadata.get("audio_sample_rate"),
            audio_channels=metadata.get("audio_channels"),
            recording_timestamp=rec_ts,
            camera_clip_number=clip_info.get("clip_number"),
            order_source=clip_info["order_source"],
        )

    @staticmethod
    def _write_manifest_atomic(manifest_path: Path, manifest: SourceManifest) -> None:
        """Write source manifest JSON atomically."""
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = manifest_path.with_suffix(".json.tmp")
        tmp_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp_path, manifest_path)

    @staticmethod
    def _clips_from_manifest(manifest_path: Path) -> list[SourceClip]:
        """Load SourceClip list from an existing source_manifest.json."""
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = SourceManifest.model_validate(data)
        return manifest.clips
