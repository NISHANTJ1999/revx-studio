"""Tests for the SQLite database layer."""

from __future__ import annotations

import pytest

from revx.constants import JobState
from revx.storage.database import RevxDatabase


class TestDatabaseConnection:
    """Test database creation and connection."""

    def test_connect_creates_db(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = RevxDatabase(db_path=db_path)
        db.connect()
        assert db_path.exists()
        db.close()

    def test_connect_twice_is_safe(self, db):
        """Calling connect on an already-connected db should work."""
        db.connect()  # second connect

    def test_close_and_reconnect(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = RevxDatabase(db_path=db_path)
        db.connect()
        db.close()
        db.connect()
        db.close()

    def test_operations_before_connect_raise(self, tmp_path):
        db = RevxDatabase(db_path=tmp_path / "test.db")
        with pytest.raises(RuntimeError, match="not connected"):
            db.get_next_day_number()


class TestJobCreation:
    """Test daily job CRUD operations."""

    def test_create_first_job(self, db):
        day_id = db.create_job()
        assert day_id == "DAY_001"

    def test_create_sequential_jobs(self, db):
        db.create_job()
        day_id2 = db.create_job()
        assert day_id2 == "DAY_002"

    def test_create_explicit_day_number(self, db):
        day_id = db.create_job(day_number=42)
        assert day_id == "DAY_042"

    def test_get_job(self, db):
        db.create_job()
        job = db.get_job("DAY_001")
        assert job is not None
        assert job["day_id"] == "DAY_001"
        assert job["state"] == JobState.FOOTAGE_DETECTED

    def test_get_nonexistent_job(self, db):
        job = db.get_job("DAY_999")
        assert job is None

    def test_get_latest_job(self, db):
        db.create_job()
        db.create_job()
        db.create_job()
        latest = db.get_latest_job()
        assert latest["day_id"] == "DAY_003"

    def test_get_active_job(self, db):
        db.create_job()
        active = db.get_active_job()
        assert active is not None
        assert active["state"] == JobState.FOOTAGE_DETECTED


class TestJobStateTransitions:
    """Test job state updates."""

    def test_update_state(self, db):
        db.create_job()
        db.update_job_state("DAY_001", JobState.INGESTING)
        job = db.get_job("DAY_001")
        assert job["state"] == JobState.INGESTING

    def test_update_state_with_error(self, db):
        db.create_job()
        db.update_job_state("DAY_001", JobState.FAILED_INGEST, "Test error")
        job = db.get_job("DAY_001")
        assert job["state"] == JobState.FAILED_INGEST
        assert job["error_message"] == "Test error"

    def test_invalid_state_raises(self, db):
        db.create_job()
        with pytest.raises(ValueError, match="Invalid job state"):
            db.update_job_state("DAY_001", "BOGUS_STATE")

    def test_full_state_sequence(self, db):
        """Walk through a complete production lifecycle."""
        db.create_job()
        states = [
            JobState.INGESTING,
            JobState.WAITING_FOR_DAILY_NOTE,
            JobState.ANALYZING,
            JobState.CLAUDE_PLANNING,
            JobState.VALIDATING_EDIT_PLAN,
            JobState.RENDERING,
            JobState.QUALITY_CHECK,
            JobState.READY_FOR_REVIEW,
        ]
        for state in states:
            db.update_job_state("DAY_001", state)
            job = db.get_job("DAY_001")
            assert job["state"] == state

    def test_completed_job_not_active(self, db):
        db.create_job()
        db.update_job_state("DAY_001", JobState.READY_FOR_REVIEW)
        active = db.get_active_job()
        assert active is None


class TestCreativeNote:
    """Test creative note submission."""

    def test_set_creative_note(self, db):
        db.create_job()
        db.set_creative_note("DAY_001", "Amazing mountain ride today!", voice_note_path="/tmp/v.webm")
        job = db.get_job("DAY_001")
        assert job["creative_note"] == "Amazing mountain ride today!"
        assert job["voice_note_path"] == "/tmp/v.webm"

    def test_incoming_file_idempotency_and_integrity(self, db):
        assert db.check_integrity() is True
        day_id = db.create_job()
        inserted_first = db.register_incoming_file(
            day_id=day_id,
            filename="DJI_0001.MP4",
            filepath="/Volumes/SSD/REVX_STUDIO/01_INCOMING/DJI_0001.MP4",
            size_bytes=5000,
        )
        inserted_second = db.register_incoming_file(
            day_id=day_id,
            filename="DJI_0001.MP4",
            filepath="/Volumes/SSD/REVX_STUDIO/01_INCOMING/DJI_0001.MP4",
            size_bytes=5000,
        )
        assert inserted_first is True
        assert inserted_second is False
        assert len(db.get_incoming_files(day_id=day_id)) == 1


class TestClipManagement:
    """Test source clip tracking."""

    def test_add_clip(self, db):
        db.create_job()
        db.add_clip(
            clip_id="DAY_001_CLIP_001",
            day_id="DAY_001",
            source_order=1,
            original_filename="DJI_0001.MP4",
            original_path="/incoming/DJI_0001.MP4",
            sha256="abc123",
            duration_seconds=120.0,
            resolution="3840x2160",
            fps=30.0,
            codec="h264",
            audio_codec="aac",
        )
        clips = db.get_clips_for_day("DAY_001")
        assert len(clips) == 1
        assert clips[0]["clip_id"] == "DAY_001_CLIP_001"

    def test_clips_ordered_by_source_order(self, db):
        db.create_job()
        for i in range(3, 0, -1):  # Insert in reverse
            db.add_clip(
                clip_id=f"DAY_001_CLIP_{i:03d}",
                day_id="DAY_001",
                source_order=i,
                original_filename=f"DJI_{i:04d}.MP4",
                original_path=f"/incoming/DJI_{i:04d}.MP4",
                sha256=f"hash_{i}",
                duration_seconds=60.0,
                resolution="1920x1080",
                fps=30.0,
                codec="h264",
            )
        clips = db.get_clips_for_day("DAY_001")
        assert [c["source_order"] for c in clips] == [1, 2, 3]

    def test_duplicate_hash_detection(self, db):
        db.create_job()
        db.add_clip(
            clip_id="DAY_001_CLIP_001",
            day_id="DAY_001",
            source_order=1,
            original_filename="DJI_0001.MP4",
            original_path="/test",
            sha256="unique_hash_123",
            duration_seconds=10.0,
            resolution="1920x1080",
            fps=30.0,
            codec="h264",
        )
        # Same hash should be detected
        result = db.is_duplicate_hash("unique_hash_123")
        assert result == "DAY_001_CLIP_001"

        # Different hash should not
        result = db.is_duplicate_hash("different_hash")
        assert result is None

    def test_update_job_clips(self, db):
        db.create_job()
        db.update_job_clips("DAY_001", clip_count=5, total_duration=600.0)
        job = db.get_job("DAY_001")
        assert job["clip_count"] == 5
        assert job["total_duration"] == 600.0


class TestRetryTracking:
    """Test retry count management."""

    def test_increment_retry(self, db):
        db.create_job()
        count = db.increment_retry("DAY_001")
        assert count == 1
        count = db.increment_retry("DAY_001")
        assert count == 2


class TestAppState:
    """Test key-value application state."""

    def test_set_and_get_state(self, db):
        db.set_state("last_import", "2024-01-15")
        assert db.get_state("last_import") == "2024-01-15"

    def test_get_missing_state_default(self, db):
        result = db.get_state("nonexistent", default="fallback")
        assert result == "fallback"

    def test_overwrite_state(self, db):
        db.set_state("key", "value1")
        db.set_state("key", "value2")
        assert db.get_state("key") == "value2"


class TestJobListing:
    """Test job listing functionality."""

    def test_list_jobs(self, db):
        for _ in range(5):
            db.create_job()
        jobs = db.list_jobs(limit=3)
        assert len(jobs) == 3
        # Should be in reverse chronological order
        assert jobs[0]["day_number"] > jobs[1]["day_number"]

    def test_list_jobs_empty(self, db):
        jobs = db.list_jobs()
        assert jobs == []
