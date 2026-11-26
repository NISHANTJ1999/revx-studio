"""Filesystem watcher for incoming footage detection.

Uses watchdog to monitor the 01_INCOMING directory for new video files.
Implements stability checking to avoid processing incomplete transfers and
ignores macOS dotfiles / AppleDouble resource forks / temporary files.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from watchdog.events import (
    FileCreatedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

from revx.constants import (
    DEFAULT_STABILITY_CHECK_INTERVAL,
    DEFAULT_STABILITY_SECONDS,
    IGNORED_TEMP_EXTENSIONS,
    SUPPORTED_VIDEO_EXTENSIONS,
)
from revx.models import IncomingFile

logger = logging.getLogger("revx.storage.watcher")


def is_supported_video_path(path: str | Path) -> bool:
    """Return True if path is a real video file (not hidden, dotfile, or temp)."""
    p = Path(path)
    if p.name.startswith("."):
        return False
    if p.suffix.lower() in IGNORED_TEMP_EXTENSIONS:
        return False
    return p.suffix in SUPPORTED_VIDEO_EXTENSIONS


class StabilityChecker:
    """Checks whether a file transfer has finished being written.

    Monitors file size over a configurable interval. A file is considered
    stable only when its size is > 0 and hasn't changed for `stability_seconds`.
    """

    def __init__(
        self,
        stability_seconds: float = DEFAULT_STABILITY_SECONDS,
        check_interval: float = DEFAULT_STABILITY_CHECK_INTERVAL,
        stop_event: Optional[threading.Event] = None,
    ):
        self.stability_seconds = stability_seconds
        self.check_interval = check_interval
        self._stop_event = stop_event

    def wait_for_stable(self, filepath: Path) -> bool:
        """Block until the file size is non-zero and stable, or stops/disappears.

        Returns:
            True if stable, False if disappeared or aborted via stop_event.
        """
        if not filepath.exists():
            return False

        last_size = -1
        stable_since: Optional[float] = None

        while True:
            if self._stop_event and self._stop_event.is_set():
                return False

            if not filepath.exists():
                logger.warning("File disappeared during stability check: %s", filepath)
                return False

            try:
                current_size = filepath.stat().st_size
            except OSError:
                return False

            now = time.monotonic()

            if current_size <= 0:
                last_size = current_size
                stable_since = None
            elif current_size != last_size:
                last_size = current_size
                stable_since = now
            elif stable_since is not None and (now - stable_since) >= self.stability_seconds:
                logger.info(
                    "File stable: %s (%d bytes, stable for %.1fs)",
                    filepath.name,
                    current_size,
                    self.stability_seconds,
                )
                return True

            if self._stop_event:
                if self._stop_event.wait(self.check_interval):
                    return False
            else:
                time.sleep(self.check_interval)


def compute_sha256(filepath: Path, chunk_size: int = 8192 * 1024) -> str:
    """Compute SHA-256 hash of a file.

    Args:
        filepath: Path to the file.
        chunk_size: Read buffer size (default 8 MB).

    Returns:
        Hex-encoded SHA-256 digest.
    """
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class IncomingHandler(FileSystemEventHandler):
    """Watchdog event handler for incoming video files.

    Filters out hidden/temp files, waits for transfer stability,
    and dispatches the registered callback with file information.
    """

    def __init__(
        self,
        on_file_ready: Callable[[IncomingFile], None],
        stability_checker: Optional[StabilityChecker] = None,
    ):
        super().__init__()
        self._on_file_ready = on_file_ready
        self._stability = stability_checker or StabilityChecker()
        self._processing: set[str] = set()
        self._lock = threading.Lock()

    def _is_video_file(self, path: str) -> bool:
        return is_supported_video_path(path)

    def on_created(self, event: FileCreatedEvent) -> None:
        if event.is_directory or not self._is_video_file(event.src_path):
            return
        self.enqueue_file(Path(event.src_path))

    def on_modified(self, event: FileModifiedEvent) -> None:
        if event.is_directory or not self._is_video_file(event.src_path):
            return
        self.enqueue_file(Path(event.src_path))

    def on_moved(self, event: FileMovedEvent) -> None:
        if event.is_directory or not self._is_video_file(event.dest_path):
            return
        self.enqueue_file(Path(event.dest_path))

    def enqueue_file(self, filepath: Path) -> None:
        """Schedule a detected video file for stability check and callback."""
        file_key = str(filepath)
        with self._lock:
            if file_key in self._processing:
                return
            self._processing.add(file_key)

        def _process() -> None:
            try:
                logger.info("New video detected: %s", filepath.name)
                if not self._stability.wait_for_stable(filepath):
                    logger.warning("File not stable or disappeared: %s", filepath.name)
                    return
                stat = filepath.stat()
                incoming = IncomingFile(
                    filename=filepath.name,
                    filepath=filepath,
                    size_bytes=stat.st_size,
                    is_stable=True,
                )
                self._on_file_ready(incoming)
            except Exception:
                logger.exception("Error processing incoming file: %s", filepath.name)
            finally:
                with self._lock:
                    self._processing.discard(file_key)

        thread = threading.Thread(
            target=_process, daemon=True, name=f"ingest-{filepath.name}"
        )
        thread.start()


class FootageWatcher:
    """Watches the 01_INCOMING directory for new video files.

    Usage:
        watcher = FootageWatcher(incoming_dir, on_file_ready=callback)
        watcher.start()
        watcher.scan_and_process_existing()
        ...
        watcher.stop()
    """

    def __init__(
        self,
        incoming_dir: Path,
        on_file_ready: Callable[[IncomingFile], None],
        stability_seconds: float = DEFAULT_STABILITY_SECONDS,
        check_interval: float = DEFAULT_STABILITY_CHECK_INTERVAL,
    ):
        self._incoming_dir = incoming_dir
        self._stop_event = threading.Event()
        self._observer = Observer()
        self._handler = IncomingHandler(
            on_file_ready=on_file_ready,
            stability_checker=StabilityChecker(
                stability_seconds=stability_seconds,
                check_interval=check_interval,
                stop_event=self._stop_event,
            ),
        )

    def start(self) -> None:
        """Start watching the incoming directory."""
        if not self._incoming_dir.exists():
            raise FileNotFoundError(
                f"Incoming directory does not exist: {self._incoming_dir}"
            )
        self._observer.schedule(self._handler, str(self._incoming_dir), recursive=False)
        self._observer.start()
        logger.info("Watching for footage in: %s", self._incoming_dir)

    def stop(self) -> None:
        """Stop the watcher cleanly."""
        self._stop_event.set()
        if self._observer.is_alive():
            self._observer.stop()
            self._observer.join(timeout=5)
        logger.info("Footage watcher stopped")

    def scan_existing(self) -> list[Path]:
        """Return sorted list of supported video files already in 01_INCOMING."""
        existing: list[Path] = []
        if self._incoming_dir.exists():
            for f in sorted(self._incoming_dir.iterdir()):
                if f.is_file() and is_supported_video_path(f):
                    existing.append(f)
        return existing

    def scan_and_process_existing(self) -> int:
        """Dispatch existing incoming files through stability checking and callback."""
        files = self.scan_existing()
        for f in files:
            self._handler.enqueue_file(f)
        return len(files)
