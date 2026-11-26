"""Integration tests for Milestone 1: SSD, watcher, DB, and daily job creation."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from revx.constants import EXPORT_SUBDIRS, SSD_VOLUME_MARKER, JobState
from revx.models import SSDStatus
from revx.service import StudioService
from tests.fixtures.generate_media import generate_test_clip


@pytest.mark.integration
class TestMilestone1EndToEnd:
    """Verify Milestone 1 acceptance criteria end-to-end."""

    def test_adding_footage_via_watcher_creates_daily_job(self, db, ssd_manager):
        """Dropping real MP4 footage into 01_INCOMING auto-creates DAY_001 and tracks files."""
        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            stability_seconds=0.4,
            stability_check_interval=0.1,
            ssd_poll_interval=60.0,
        )
        service.start()
        try:
            incoming = ssd_manager.incoming_dir
            assert incoming is not None

            # Drop macOS AppleDouble junk file (must be ignored)
            (incoming / "._DJI_0001.MP4").write_bytes(b"appledouble")
            # Drop 0-byte incomplete placeholder (must NOT be accepted)
            (incoming / "DJI_0000.MP4").write_bytes(b"")

            # Generate real synthetic clips directly into incoming
            generate_test_clip(incoming / "DJI_0001.MP4", duration=1.0, resolution="320x240")
            generate_test_clip(incoming / "DJI_0002.MP4", duration=1.0, resolution="320x240")

            # Wait for watchdog + stability detection
            deadline = time.monotonic() + 8.0
            tracked = []
            while time.monotonic() < deadline:
                tracked = db.get_incoming_files(day_id="DAY_001")
                if len(tracked) == 2:
                    break
                time.sleep(0.15)

            assert len(tracked) == 2, f"Expected 2 tracked files, got {tracked}"
            filenames = sorted(item["filename"] for item in tracked)
            assert filenames == ["DJI_0001.MP4", "DJI_0002.MP4"]

            # Verify only ONE job created (duplicate job prevention)
            jobs = db.list_jobs()
            assert len(jobs) == 1
            job = jobs[0]
            assert job["day_id"] == "DAY_001"
            assert job["state"] == JobState.WAITING_FOR_DAILY_NOTE
            assert job["clip_count"] == 2

            # Verify export folder structure created for DAY_001
            day_exports = ssd_manager.exports_dir / "DAY_001"
            assert day_exports.exists()
            for sub in EXPORT_SUBDIRS:
                assert (day_exports / sub).exists()

            # Submit daily note through coordinator (Milestone 1 persistence check)
            updated = service.submit_daily_note(
                "DAY_001",
                "Sunset ride through the canyon",
                auto_ingest=False,
            )
            assert updated["creative_note"] == "Sunset ride through the canyon"
        finally:
            service.stop()

    def test_existing_footage_scanned_on_startup(self, db, ssd_manager):
        """Footage copied before REVX Studio starts is picked up on startup."""
        incoming = ssd_manager.incoming_dir
        assert incoming is not None
        generate_test_clip(incoming / "DJI_0010.MP4", duration=1.0, resolution="320x240")

        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            stability_seconds=0.3,
            stability_check_interval=0.1,
            ssd_poll_interval=60.0,
        )
        service.start()
        try:
            deadline = time.monotonic() + 5.0
            job = None
            while time.monotonic() < deadline:
                job = db.get_job("DAY_001")
                if job and job["clip_count"] == 1:
                    break
                time.sleep(0.1)

            assert job is not None
            assert job["state"] == JobState.WAITING_FOR_DAILY_NOTE
            assert job["clip_count"] == 1
        finally:
            service.stop()

    def test_late_footage_during_frozen_job_flagged_for_recovery(self, db, ssd_manager):
        """Footage arriving after a job is frozen must not mix into it or start DAY_002."""
        day1 = db.create_job()
        db.update_job_state(day1, JobState.RENDERING)

        service = StudioService(db=db, ssd_manager=ssd_manager)
        late_clip = ssd_manager.incoming_dir / "DJI_0099.MP4"
        generate_test_clip(late_clip, duration=1.0, resolution="320x240")

        from revx.models import IncomingFile
        assigned = service.handle_incoming_file(
            IncomingFile(
                filename=late_clip.name,
                filepath=late_clip,
                size_bytes=late_clip.stat().st_size,
                is_stable=True,
            )
        )
        assert assigned is None
        assert len(db.list_jobs()) == 1
        recovery = db.get_recovery_files()
        assert len(recovery) == 1
        assert recovery[0]["filename"] == "DJI_0099.MP4"

    def test_next_day_created_after_previous_completes(self, db, ssd_manager):
        """Once DAY_001 is READY_FOR_REVIEW, new footage creates DAY_002."""
        day1 = db.create_job()
        db.update_job_state(day1, JobState.READY_FOR_REVIEW)

        service = StudioService(db=db, ssd_manager=ssd_manager)
        clip = ssd_manager.incoming_dir / "DJI_0201.MP4"
        generate_test_clip(clip, duration=1.0, resolution="320x240")

        from revx.models import IncomingFile
        assigned = service.handle_incoming_file(
            IncomingFile(
                filename=clip.name,
                filepath=clip,
                size_bytes=clip.stat().st_size,
                is_stable=True,
            )
        )
        assert assigned == "DAY_002"
        assert db.get_job("DAY_002")["state"] == JobState.WAITING_FOR_DAILY_NOTE

    def test_ssd_disconnection_detected_never_mistakes_empty_dir(self, db, ssd_manager):
        """Removing SSD marker or SSD root causes disconnect detection."""
        assert ssd_manager.get_status()[0] == SSDStatus.CONNECTED
        # Remove marker to simulate missing SSD / empty stale directory
        marker = ssd_manager.ssd_root / SSD_VOLUME_MARKER
        marker.unlink()

        status, info = ssd_manager.get_status()
        assert status == SSDStatus.DISCONNECTED
        assert info is None
        with pytest.raises(RuntimeError):
            ssd_manager.verify_ssd()

    def test_insufficient_disk_space_pauses_production(self, db, ssd_manager):
        """Low disk space (<20 GB) pauses ingestion and marks job NEEDS_ATTENTION."""
        day1 = db.create_job()
        service = StudioService(db=db, ssd_manager=ssd_manager)

        clip = ssd_manager.incoming_dir / "DJI_0301.MP4"
        generate_test_clip(clip, duration=1.0, resolution="320x240")

        from collections import namedtuple

        from revx.models import IncomingFile
        DiskUsage = namedtuple("usage", ["total", "used", "free"])

        with patch("revx.storage.ssd_manager.shutil.disk_usage") as mock_usage:
            mock_usage.return_value = DiskUsage(
                total=1000 * 1024**3,
                used=990 * 1024**3,
                free=10 * 1024**3,  # 10 GB < 20 GB critical threshold
            )
            has_space, msg = ssd_manager.has_sufficient_space()
            assert has_space is False
            assert "CRITICAL" in msg

            assigned = service.handle_incoming_file(
                IncomingFile(
                    filename=clip.name,
                    filepath=clip,
                    size_bytes=clip.stat().st_size,
                    is_stable=True,
                )
            )
            assert assigned is None
            assert db.get_job(day1)["state"] == JobState.NEEDS_ATTENTION
