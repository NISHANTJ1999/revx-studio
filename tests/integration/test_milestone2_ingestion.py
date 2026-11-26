"""Milestone 2 integration tests: metadata, chronological sorting, manifests, and recovery."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from revx.constants import JobState
from revx.ingestion import IngestionError, IngestionPipeline
from revx.models import IncomingFile, SourceManifest
from revx.service import StudioService
from revx.storage.file_watcher import compute_sha256
from tests.fixtures.generate_media import generate_test_clip


def _make_clip_no_creation_time(output: Path, duration: float = 1.0, color: str = "blue") -> Path:
    """Create a synthetic clip WITHOUT embedded creation_time metadata."""
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s=320x240:d={duration}:r=30",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}:sample_rate=48000",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "35",
            "-c:a", "aac", "-b:a", "32k",
            "-pix_fmt", "yuv420p",
            "-map_metadata", "-1",
            "-t", str(duration),
            str(output),
        ],
        capture_output=True,
        timeout=30,
        check=True,
    )
    return output


@pytest.mark.integration
class TestMilestone2IngestionAndManifest:
    """Verify Milestone 2 acceptance criteria thoroughly."""

    def test_sorting_ignores_filesystem_mtime_uses_camera_timestamp_and_tz(self, db, ssd_manager):
        """Mixed-timezone embedded timestamps sort chronologically regardless of mtime."""
        incoming = ssd_manager.incoming_dir
        originals = ssd_manager.originals_dir

        # Clip A: 08:00 UTC (08:00Z)
        # Clip B: 09:00 UTC (14:30+05:30)
        # Clip C: 10:00 UTC (10:00Z)
        t_a = datetime(2026, 11, 26, 8, 0, 0, tzinfo=timezone.utc)
        t_b = datetime(2026, 11, 26, 14, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        t_c = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)

        # Write files in scrambled order AND set inverted filesystem mtimes
        c_path = generate_test_clip(incoming / "CLIP_C.MP4", duration=1.0, resolution="320x240", creation_time=t_c, color="red")
        b_path = generate_test_clip(incoming / "CLIP_B.MP4", duration=1.0, resolution="320x240", creation_time=t_b, color="green")
        a_path = generate_test_clip(incoming / "CLIP_A.MP4", duration=1.0, resolution="320x240", creation_time=t_a, color="blue")

        # Invert mtimes: make A look newest and C look oldest on filesystem
        os.utime(c_path, (1000, 1000))
        os.utime(b_path, (2000, 2000))
        os.utime(a_path, (3000, 3000))

        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        clips = pipeline.ingest_files([c_path, b_path, a_path], day_id)

        assert [c.original_filename for c in clips] == ["CLIP_A.MP4", "CLIP_B.MP4", "CLIP_C.MP4"]
        assert [c.source_order for c in clips] == [1, 2, 3]
        assert all(c.order_source == "embedded_timestamp" for c in clips)

    def test_dji_action4_filename_sorting_when_no_embedded_timestamp(self, db, ssd_manager):
        """DJI_YYYYMMDDHHMMSS_NNNN_D.MP4 filenames sort accurately without creation_time."""
        incoming = ssd_manager.incoming_dir
        originals = ssd_manager.originals_dir

        f2 = _make_clip_no_creation_time(incoming / "DJI_20261126113000_0002_D.MP4", color="green")
        f1 = _make_clip_no_creation_time(incoming / "DJI_20261126091500_0001_D.MP4", color="blue")
        f3 = _make_clip_no_creation_time(incoming / "DJI_20261126164500_0003_D.MP4", color="red")

        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        clips = pipeline.ingest_files([f2, f3, f1], day_id)

        assert [c.original_filename for c in clips] == [
            "DJI_20261126091500_0001_D.MP4",
            "DJI_20261126113000_0002_D.MP4",
            "DJI_20261126164500_0003_D.MP4",
        ]
        assert [c.camera_clip_number for c in clips] == [1, 2, 3]
        assert all(c.order_source == "filename_timestamp" for c in clips)

    def test_manifest_order_fallback_when_no_timestamp_or_clip_number(self, db, ssd_manager):
        """Files lacking both timestamps and clip numbers preserve ingestion manifest order."""
        incoming = ssd_manager.incoming_dir
        originals = ssd_manager.originals_dir

        # Names intentionally non-alphabetical relative to arrival order
        first = _make_clip_no_creation_time(incoming / "zebra.mp4", color="blue")
        second = _make_clip_no_creation_time(incoming / "alpha.mp4", color="green")

        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        clips = pipeline.ingest_files([first, second], day_id)

        assert [c.original_filename for c in clips] == ["zebra.mp4", "alpha.mp4"]
        assert all(c.order_source == "manifest_order" for c in clips)

    def test_immutable_source_manifest_and_idempotent_rerun(self, db, ssd_manager):
        """source_manifest.json is written, valid, hash-verified, and idempotent on re-run."""
        incoming = ssd_manager.incoming_dir
        originals = ssd_manager.originals_dir

        c1 = generate_test_clip(incoming / "DJI_0001.MP4", duration=1.0, resolution="320x240", color="blue")
        c2 = generate_test_clip(incoming / "DJI_0002.MP4", duration=1.0, resolution="320x240", color="green")

        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        clips = pipeline.ingest_files([c1, c2], day_id)

        manifest_path = pipeline.get_manifest_path(day_id)
        assert manifest_path.exists()
        assert len(list((originals / day_id).iterdir())) == 2  # only pure video clips in 02_ORIGINALS

        manifest = SourceManifest.model_validate(json.loads(manifest_path.read_text()))
        assert manifest.day_id == day_id
        assert manifest.source_count == 2
        assert len(manifest.clips) == 2

        # Verify SHA-256 of copied originals matches source files
        for src, clip in zip([c1, c2], clips, strict=True):
            assert clip.organized_path.exists()
            assert compute_sha256(clip.organized_path) == compute_sha256(src)

        # Re-running ingest_files on same day returns existing manifest without duplication
        rerun_clips = pipeline.ingest_files([c1, c2], day_id)
        assert [c.clip_id for c in rerun_clips] == ["DAY_001_CLIP_001", "DAY_001_CLIP_002"]
        assert len(db.get_clips_for_day(day_id)) == 2

    def test_intra_batch_duplicate_rejected(self, db, ssd_manager):
        """Identical files within the same batch are deduplicated via SHA-256."""
        incoming = ssd_manager.incoming_dir
        originals = ssd_manager.originals_dir

        c1 = generate_test_clip(incoming / "DJI_0001.MP4", duration=1.0, resolution="320x240")
        c2 = incoming / "DJI_0002_COPY.MP4"
        shutil.copy2(c1, c2)

        day_id = db.create_job()
        pipeline = IngestionPipeline(db=db, originals_dir=originals)
        clips = pipeline.ingest_files([c1, c2], day_id)
        assert len(clips) == 1

    def test_multiday_old_incoming_files_do_not_retrigger_new_day(self, db, ssd_manager):
        """Old clips left untouched in 01_INCOMING must never recreate a duplicate day."""
        service = StudioService(db=db, ssd_manager=ssd_manager, auto_analyze=False)
        incoming = ssd_manager.incoming_dir

        c1 = generate_test_clip(incoming / "DJI_0001.MP4", duration=1.0, resolution="320x240")
        day1 = service.handle_incoming_file(
            IncomingFile(filename=c1.name, filepath=c1, size_bytes=c1.stat().st_size, is_stable=True)
        )
        assert day1 == "DAY_001"

        job = service.submit_daily_note(day1, "Day 1 ride complete", run_async=False, auto_ingest=True)
        assert job["state"] == JobState.INGESTED
        assert c1.exists()  # original never deleted

        # Mark DAY_001 completed
        db.update_job_state(day1, JobState.READY_FOR_REVIEW)

        # Rescanning c1 must NOT start DAY_002
        rescan_result = service.handle_incoming_file(
            IncomingFile(filename=c1.name, filepath=c1, size_bytes=c1.stat().st_size, is_stable=True)
        )
        assert rescan_result is None
        assert len(db.list_jobs()) == 1

        # Dropping genuinely new footage DOES start DAY_002
        c2 = generate_test_clip(incoming / "DJI_0002.MP4", duration=1.0, resolution="320x240", color="red")
        day2 = service.handle_incoming_file(
            IncomingFile(filename=c2.name, filepath=c2, size_bytes=c2.stat().st_size, is_stable=True)
        )
        assert day2 == "DAY_002"

    def test_corrupt_incoming_triggers_failed_ingest_without_deleting(self, db, ssd_manager):
        """Invalid-only footage transitions cleanly to FAILED_INGEST and preserves files."""
        service = StudioService(db=db, ssd_manager=ssd_manager)
        bad = ssd_manager.incoming_dir / "CORRUPT.MP4"
        bad.write_bytes(b"not a real mp4 stream" * 50)

        day_id = service.handle_incoming_file(
            IncomingFile(filename=bad.name, filepath=bad, size_bytes=bad.stat().st_size, is_stable=True)
        )
        assert day_id == "DAY_001"

        with pytest.raises(IngestionError):
            service.submit_daily_note(day_id, "Corrupt test", run_async=False, auto_ingest=True)

        job = db.get_job(day_id)
        assert job["state"] == JobState.FAILED_INGEST
        assert job["retry_count"] == 1
        assert bad.exists()
