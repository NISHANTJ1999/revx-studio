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
- **Milestone 3**: Scene-boundary detection (`PySceneDetect`), adaptive representative frame extraction + stamped contact sheets, OpenCV quality/exposure/blur metrics, audio extraction, local Whisper transcription (`transcript.json` + `.srt` + voice notes), and `720p`/`1080p` proxies.

---

## Milestone 2: Automatic Ingestion, Metadata Extraction, Source Manifest & Chronological Sorting

**Status**: Verified & Complete (2026-11-26)

### What Was Built
- **Rich FFprobe & DJI Metadata Extraction** (`src/revx/media/ffprobe.py`):
  - Extracts duration, dimensions, resolution, FPS (`avg_frame_rate` / `r_frame_rate`), codec, profile, `pix_fmt`, bit depth (`8-bit` vs `10-bit`), color space/transfer/primaries, conservative color profile classification (`d_log_m` vs `rec709`), audio codec/sample rate/channels, and embedded creation timestamps.
  - Parses real DJI Osmo Action 4 filenames (`DJI_YYYYMMDDHHMMSS_NNNN_D.MP4`) alongside classic `DJI_NNNN.MP4`.
- **Chronological Ingestion & Immutable Manifest** (`src/revx/ingestion.py`, `src/revx/models.py`):
  - Strict chronological sorting ignoring filesystem modification dates: (1) UTC-normalized embedded/filename camera timestamps, (2) sequential camera clip number, (3) ingestion manifest order fallback.
  - SHA-256 deduplication across SQLite history (`known_hashes`) and within the same batch; verified atomic copy (`shutil.copy2` -> post-copy SHA-256 check -> `os.replace`) into `02_ORIGINALS/DAY_NNN/` without altering or deleting files in `01_INCOMING/`.
  - Writes immutable `03_WORKSPACE/ANALYSIS/DAY_NNN_source_manifest.json` (`SourceManifest` model) and records `manifest_sha256` and `manifest_path` idempotently.
- **Post-Brief Automation & Controlled Recovery** (`src/revx/service.py`, `src/revx/storage/database.py`, `src/revx/api/dashboard.py`, `src/revx/cli.py`):
  - Submitting the daily creative brief on `http://127.0.0.1:8765` freezes the day's incoming files and triggers `IngestionPipeline` automatically, transitioning to `INGESTED`.
  - Files previously handled in `01_INCOMING/` are skipped idempotently across restarts/subsequent days without ever deleting originals.
  - Dashboard displays the chronological `Source Manifest` table (`GET /api/job/{day_id}/manifest`) and controlled recovery actions (`/recovery/assign-next-day`, `/recovery/dismiss/{file_id}`) for late `RECOVERY_FLAGGED` arrivals.

### Verification Evidence (Observed)
- `ruff check src tests`: **All checks passed** (0 errors).
- `pytest -v --tb=short`: **104 passed in 4.77s**, including new unit and integration coverage in `tests/unit/test_ffprobe.py`, `tests/unit/test_dashboard.py`, and `tests/integration/test_milestone2_ingestion.py` (mixed-timezone timestamps with inverted `mtime`, DJI Action 4 filenames without embedded metadata, manifest fallback order, atomic manifest idempotency, intra-batch duplicate rejection, multi-day non-reingestion, corrupt file `FAILED_INGEST`, and dashboard recovery routes).
