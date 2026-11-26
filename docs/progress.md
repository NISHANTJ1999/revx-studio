# REVX Studio — Progress Log

## Milestone 1: Foundation, SSD Manager, File Watcher, SQLite & Dashboard

**Status**: Verified & Complete (2026-11-26)

### What Was Built
- **Project Scaffold & Tooling**: `pyproject.toml`, `uv` Python 3.14.3 `.venv`, `revx` CLI entrypoint, `scripts/{start.sh,stop.sh,diag.sh,com.revx.studio.plist.template}`.
- **External SSD & Storage Management** (`src/revx/storage/ssd_manager.py`):
  - macOS `diskutil info -plist` discovery and `os.path.ismount` + `.revx_volume.json` verification.
  - Strict UUID matching so a different drive with the same volume name is rejected, and unmounted directories on internal disk are never mistaken for the SSD.
  - Automatic creation of `REVX_STUDIO/{01_INCOMING,02_ORIGINALS,03_WORKSPACE,04_EXPORTS,05_ASSETS,06_ARCHIVE}` and per-day `04_EXPORTS/DAY_NNN` subdirectories.
  - Storage threshold checks (`50 GB` warning, `20 GB` critical pause) and secondary archive drive setup support.
- **SQLite State Store** (`src/revx/storage/database.py`):
  - WAL-mode SQLite database in `~/Library/Application Support/REVXStudio/database/revx_studio.db`.
  - Tables: `daily_jobs`, `incoming_files`, `source_clips`, `known_hashes`, `app_state` plus `PRAGMA integrity_check`.
- **File Watcher & Stability Checking** (`src/revx/storage/file_watcher.py`):
  - `watchdog` monitoring on `01_INCOMING` (`on_created`, `on_modified`, `on_moved`) plus startup scan (`scan_and_process_existing`).
  - Ignores macOS AppleDouble (`._*`), `.DS_Store`, `.tmp`/`.part` files, and 0-byte incomplete placeholders; verifies byte-size stability before dispatching.
- **Production Coordinator** (`src/revx/service.py`):
  - Automatically creates `DAY_001` when stable footage arrives, prevents duplicate jobs for multiple clips, flags late files during frozen jobs into `RECOVERY_FLAGGED`, and pauses/resumes on SSD disconnect/reconnect.
- **Local Dashboard & CLI** (`src/revx/api/dashboard.py`, `src/revx/cli.py`):
  - FastAPI + Jinja2 dashboard bound strictly to `127.0.0.1:8765`, including `/health`, `/api/status`, `/api/jobs`, `/api/job/{day_id}`, `/api/volumes`, `/api/setup-ssd`, `/submit-note`, and in-browser Web `MediaRecorder` voice-note capture.
  - CLI commands: `revx start`, `revx stop`, `revx status`, `revx setup-ssd`, `revx setup-archive`, `revx diag`.

### Verification Evidence (Observed)
- `ruff check src tests`: **All checks passed** (0 errors).
- `pytest -v`: **91 passed in 3.96s** covering:
  - SSD creation, disk-image/read-only volume filtering, UUID mismatch rejection, unmounted/internal path rejection, disconnect detection, critical storage pause.
  - SQLite job CRUD, state transitions, `incoming_files` idempotency, SHA-256 duplicate tracking, integrity check.
  - Stability checker (stable, disappearing, growing, 0-byte files), AppleDouble filtering, `FootageWatcher` startup scan and live drop detection creating `DAY_001` + `04_EXPORTS/DAY_001/...`.
  - Frozen-job late-file `RECOVERY_FLAGGED` isolation and sequential `DAY_002` creation after `READY_FOR_REVIEW`.
  - FastAPI dashboard routes, `/health`, and text + voice-note submission.
  - FFprobe and synthetic FFmpeg ingestion chronological sorting (`source_order` verified).
- **Physical External SSD Verification (`/Volumes/NISHANT`)**:
  - `revx setup-ssd /Volumes/NISHANT` initialized `/Volumes/NISHANT/REVX_STUDIO` (`Volume UUID: E1885F6C-F50C-44D1-9CDF-A445C6069AE3`, `494.6 GB free / 931.5 GB total`, `REVX ID: 44236f2d9b4e4f958f2c6c3f91da7c22`).
  - Live `revx start` -> `FootageWatcher` active on `/Volumes/NISHANT/REVX_STUDIO/01_INCOMING`, `/health` & `/api/status` returned live `NISHANT` status, and `revx stop` + `revx diag` exited cleanly.

### Platform Observations Recorded
- Local Homebrew FFmpeg `8.0.1_4` includes `h264_videotoolbox`, `lut3d`, `loudnorm`, `overlay`, and `drawbox`, but omits `drawtext` and `subtitles`/`ass`. Test media generation was adapted cleanly, and Milestone 6 title/caption rendering is planned around PNG/Pillow + `overlay` (or `ffmpeg-full`).

### Next Step
- **Milestone 2**: Wire `StudioService` note submission to trigger `IngestionPipeline` automatically, emit immutable `source_manifest.json` per day, and add controlled recovery resolution for `RECOVERY_FLAGGED` files.
