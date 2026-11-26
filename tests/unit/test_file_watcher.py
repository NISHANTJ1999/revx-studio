"""Tests for the file watcher and stability checker."""

from __future__ import annotations

import threading
import time

import pytest

from revx.storage.file_watcher import (
    FootageWatcher,
    IncomingHandler,
    StabilityChecker,
    compute_sha256,
)


class TestStabilityChecker:
    """Test file transfer stability detection."""

    def test_stable_file(self, tmp_path):
        """A file that doesn't change should be detected as stable."""
        f = tmp_path / "test.mp4"
        f.write_bytes(b"x" * 1000)

        checker = StabilityChecker(stability_seconds=0.5, check_interval=0.1)
        result = checker.wait_for_stable(f)
        assert result is True

    def test_disappeared_file(self, tmp_path):
        """A file that disappears should return False."""
        f = tmp_path / "ghost.mp4"
        # File doesn't exist
        checker = StabilityChecker(stability_seconds=0.5, check_interval=0.1)
        result = checker.wait_for_stable(f)
        assert result is False

    def test_growing_file_eventually_stable(self, tmp_path):
        """A file that grows then stops should eventually be stable."""
        f = tmp_path / "growing.mp4"
        f.write_bytes(b"x" * 100)

        def grow_then_stop():
            time.sleep(0.1)
            with open(f, "ab") as fh:
                fh.write(b"y" * 100)
            time.sleep(0.1)
            with open(f, "ab") as fh:
                fh.write(b"z" * 100)
            # then stop writing

        t = threading.Thread(target=grow_then_stop, daemon=True)
        t.start()

        checker = StabilityChecker(stability_seconds=0.5, check_interval=0.1)
        result = checker.wait_for_stable(f)
        assert result is True
        t.join()


class TestSHA256:
    """Test SHA-256 hash computation."""

    def test_compute_hash(self, tmp_path):
        f = tmp_path / "test.bin"
        f.write_bytes(b"hello world")
        h = compute_sha256(f)
        assert len(h) == 64  # SHA-256 hex digest
        assert h == "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"

    def test_same_content_same_hash(self, tmp_path):
        f1 = tmp_path / "a.bin"
        f2 = tmp_path / "b.bin"
        f1.write_bytes(b"test data")
        f2.write_bytes(b"test data")
        assert compute_sha256(f1) == compute_sha256(f2)

    def test_different_content_different_hash(self, tmp_path):
        f1 = tmp_path / "a.bin"
        f2 = tmp_path / "b.bin"
        f1.write_bytes(b"data1")
        f2.write_bytes(b"data2")
        assert compute_sha256(f1) != compute_sha256(f2)


class TestIncomingHandler:
    """Test the watchdog event handler."""

    def test_filters_non_video_files(self):
        handler = IncomingHandler(on_file_ready=lambda x: None)
        assert handler._is_video_file("/path/to/file.mp4") is True
        assert handler._is_video_file("/path/to/file.MP4") is True
        assert handler._is_video_file("/path/to/file.mov") is True
        assert handler._is_video_file("/path/to/._DJI_0001.MP4") is False
        assert handler._is_video_file("/path/to/.DS_Store") is False
        assert handler._is_video_file("/path/to/file.mp4.part") is False
        assert handler._is_video_file("/path/to/file.txt") is False
        assert handler._is_video_file("/path/to/file.jpg") is False

    def test_zero_byte_file_not_stable(self, tmp_path):
        """A 0-byte incomplete placeholder must wait until aborted or non-zero."""
        f = tmp_path / "empty.mp4"
        f.write_bytes(b"")
        stop = threading.Event()
        checker = StabilityChecker(stability_seconds=0.2, check_interval=0.05, stop_event=stop)
        threading.Timer(0.25, stop.set).start()
        assert checker.wait_for_stable(f) is False


class TestFootageWatcher:
    """Test the footage watcher."""

    def test_scan_existing_finds_videos(self, tmp_path):
        """scan_existing should find MP4 files in the directory."""
        (tmp_path / "DJI_0001.MP4").write_bytes(b"fake")
        (tmp_path / "DJI_0002.MP4").write_bytes(b"fake")
        (tmp_path / "readme.txt").write_text("not a video")

        watcher = FootageWatcher(
            incoming_dir=tmp_path,
            on_file_ready=lambda x: None,
        )
        existing = watcher.scan_existing()
        assert len(existing) == 2

    def test_scan_existing_empty_dir(self, tmp_path):
        watcher = FootageWatcher(
            incoming_dir=tmp_path,
            on_file_ready=lambda x: None,
        )
        assert watcher.scan_existing() == []

    def test_scan_existing_sorted(self, tmp_path):
        """Files should be returned in sorted order."""
        (tmp_path / "DJI_0003.MP4").write_bytes(b"fake")
        (tmp_path / "DJI_0001.MP4").write_bytes(b"fake")
        (tmp_path / "DJI_0002.MP4").write_bytes(b"fake")

        watcher = FootageWatcher(
            incoming_dir=tmp_path,
            on_file_ready=lambda x: None,
        )
        existing = watcher.scan_existing()
        names = [f.name for f in existing]
        assert names == ["DJI_0001.MP4", "DJI_0002.MP4", "DJI_0003.MP4"]

    def test_start_nonexistent_dir_raises(self, tmp_path):
        watcher = FootageWatcher(
            incoming_dir=tmp_path / "nonexistent",
            on_file_ready=lambda x: None,
        )
        with pytest.raises(FileNotFoundError):
            watcher.start()
