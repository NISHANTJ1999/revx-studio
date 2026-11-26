"""Integration test: full ingestion pipeline with synthetic footage.

Verifies that adding footage to 01_INCOMING creates the correct daily job,
organizes clips into 02_ORIGINALS in chronological order, and maintains
source sequence integrity.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from revx.constants import SSD_ROOT_NAME, JobState
from revx.ingestion import IngestionError, IngestionPipeline


def _make_clip(
    output: Path,
    duration: float = 2.0,
    clip_num: int = 1,
    creation_time: datetime | None = None,
    color: str = "blue",
) -> Path:
    """Generate a minimal synthetic clip."""
    output.parent.mkdir(parents=True, exist_ok=True)
    ct = creation_time or datetime.now()
    ts = ct.strftime("%Y-%m-%dT%H:%M:%S.000000Z")

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s=320x240:d={duration}:r=30",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}:sample_rate=48000",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "35",
            "-c:a", "aac", "-b:a", "32k",
            "-pix_fmt", "yuv420p",
            "-metadata", f"creation_time={ts}",
            "-t", str(duration),
            str(output),
        ],
        capture_output=True, timeout=30, check=True,
    )
    return output


@pytest.mark.integration
class TestIngestionPipeline:
    """Test the complete ingestion pipeline with real video files."""

    def test_ingest_chronological_order(self, db, ssd_dir):
        """Clips must be organized in chronological order based on recording time."""
        incoming = ssd_dir / SSD_ROOT_NAME / "01_INCOMING"
        originals = ssd_dir / SSD_ROOT_NAME / "02_ORIGINALS"

        base_time = datetime(2024, 7, 15, 8, 0, 0)

        # Create clips in REVERSE chronological order to test sorting
        clips = []
        for i in [3, 1, 2]:  # Intentionally out of order
            clip_time = base_time + timedelta(hours=i)
            path = _make_clip(
                incoming / f"DJI_{i:04d}.MP4",
                clip_num=i,
                creation_time=clip_time,
                color=["blue", "green", "red"][i - 1],
            )
            clips.append(path)

        # Create a job
        day_id = db.create_job()
        assert day_id == "DAY_001"

        # Run ingestion
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        result = pipeline.ingest_files(
            incoming_files=sorted(incoming.iterdir()),
            day_id=day_id,
        )

        # Verify chronological order
        assert len(result) == 3
        for i, clip in enumerate(result):
            assert clip.source_order == i + 1

        # Verify timestamps are ascending
        timestamps = [c.recording_timestamp for c in result if c.recording_timestamp]
        assert len(timestamps) == 3
        for i in range(len(timestamps) - 1):
            assert timestamps[i] <= timestamps[i + 1], (
                f"Clips not in chronological order: {timestamps[i]} > {timestamps[i+1]}"
            )

        # Verify files exist in originals
        day_dir = originals / day_id
        assert day_dir.exists()
        organized = sorted(day_dir.iterdir())
        assert len(organized) == 3

        # Verify database state
        job = db.get_job(day_id)
        assert job["state"] == JobState.WAITING_FOR_DAILY_NOTE
        assert job["clip_count"] == 3
        assert job["total_duration"] > 0

        db_clips = db.get_clips_for_day(day_id)
        assert len(db_clips) == 3
        assert [c["source_order"] for c in db_clips] == [1, 2, 3]

    def test_duplicate_detection(self, db, ssd_dir):
        """Duplicate files (same SHA-256) should be rejected."""
        incoming = ssd_dir / SSD_ROOT_NAME / "01_INCOMING"
        originals = ssd_dir / SSD_ROOT_NAME / "02_ORIGINALS"

        clip = _make_clip(incoming / "DJI_0001.MP4")

        # First ingest
        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        result = pipeline.ingest_files([clip], day_id)
        assert len(result) == 1

        # Copy the same file and try again
        import shutil
        duplicate = incoming / "DJI_0002.MP4"
        shutil.copy2(clip, duplicate)

        day_id2 = db.create_job()
        # The duplicate should be detected and skipped
        with pytest.raises(IngestionError, match="No valid video"):
            pipeline.ingest_files([duplicate], day_id2)

    def test_no_valid_files_raises(self, db, ssd_dir):
        """Ingesting a directory with no valid videos should raise."""
        incoming = ssd_dir / SSD_ROOT_NAME / "01_INCOMING"
        originals = ssd_dir / SSD_ROOT_NAME / "02_ORIGINALS"

        # Create a non-video file
        (incoming / "readme.txt").write_text("not a video")

        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        with pytest.raises(IngestionError):
            pipeline.ingest_files([incoming / "readme.txt"], day_id)

    def test_original_files_not_deleted(self, db, ssd_dir):
        """Originals in 01_INCOMING must never be deleted during ingestion."""
        incoming = ssd_dir / SSD_ROOT_NAME / "01_INCOMING"
        originals = ssd_dir / SSD_ROOT_NAME / "02_ORIGINALS"

        clip = _make_clip(incoming / "DJI_0001.MP4")
        original_size = clip.stat().st_size

        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        pipeline.ingest_files([clip], day_id)

        # Original must still exist and be unchanged
        assert clip.exists()
        assert clip.stat().st_size == original_size


@pytest.mark.integration
class TestEndToEndJobFlow:
    """Test the complete flow from footage detection to daily job creation."""

    def test_footage_creates_job_and_ingests(self, db, ssd_dir):
        """Full flow: footage arrives → job created → ingested → waiting for note."""
        incoming = ssd_dir / SSD_ROOT_NAME / "01_INCOMING"
        originals = ssd_dir / SSD_ROOT_NAME / "02_ORIGINALS"

        # Simulate a day's footage (3 clips, morning to afternoon)
        base_time = datetime(2024, 7, 15, 9, 0, 0)
        for i in range(1, 4):
            _make_clip(
                incoming / f"DJI_{i:04d}.MP4",
                clip_num=i,
                creation_time=base_time + timedelta(hours=i * 2),
                color=["blue", "green", "red"][i - 1],
            )

        # Create job
        day_id = db.create_job()
        assert day_id == "DAY_001"
        job = db.get_job(day_id)
        assert job["state"] == JobState.FOOTAGE_DETECTED

        # Run ingestion
        files = sorted(f for f in incoming.iterdir() if f.suffix == ".MP4")
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        clips = pipeline.ingest_files(files, day_id)

        assert len(clips) == 3
        job = db.get_job(day_id)
        assert job["state"] == JobState.WAITING_FOR_DAILY_NOTE
        assert job["clip_count"] == 3

        # Submit creative note
        db.set_creative_note(day_id, "Amazing mountain pass today! Best view at summit.")
        job = db.get_job(day_id)
        assert job["creative_note"] is not None
        assert "mountain" in job["creative_note"]

        # Verify chronological integrity
        db_clips = db.get_clips_for_day(day_id)
        orders = [c["source_order"] for c in db_clips]
        assert orders == sorted(orders), "Clips must be in ascending source_order"

        # Verify originals structure
        day_dir = originals / day_id
        assert day_dir.exists()
        assert len(list(day_dir.iterdir())) == 3
