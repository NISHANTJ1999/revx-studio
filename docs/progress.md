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

## Milestone 3: Local Media Intelligence, Contact Sheets, Whisper & Proxies

**Status**: Verified & Complete (2026-11-26)

### What Was Built
- **Scene Boundaries & Defensive Chunking** (`src/revx/media/scene_detector.py`):
  - Uses PySceneDetect `ContentDetector` and defensively merges micro-scenes (`<1.5s`) and splits long continuous riding clips (`>25s`) into bounded chunks (`is_fallback_chunk=True`).
- **OpenCV Image-Quality & Exposure Analysis** (`src/revx/media/quality_analyzer.py`):
  - Computes Laplacian variance sharpness, mean brightness, over/underexposed pixel fractions, per-frame quality flags, and aggregated `ClipQualityReport` usability scores.
- **Adaptive Frame Extraction & Storyboards** (`src/revx/media/frame_extractor.py`, `src/revx/media/contact_sheet.py`):
  - Samples frames within strict adaptive budgets (`MAX_FRAMES_PER_CLIP`, `MAX_TOTAL_FRAMES_PER_DAY`), selects sharpest candidates near scene midpoints, stamps `clip_id`, timestamp, scene ID, and quality flag onto every thumbnail, and builds `4x4` JPEG storyboards (`contact_sheet_001.jpg`, ...).
  - Supports conditional dense evidence extraction only when candidate highlight confidence is uncertain.
- **Audio Extraction & Local Whisper Transcription** (`src/revx/media/audio_extractor.py`, `src/revx/media/transcriber.py`):
  - Extracts 16 kHz mono PCM WAV via FFmpeg (skipping silent/video-only clips cleanly), loads PCM directly via Python `wave` + NumPy into `faster-whisper` (`vad_filter=True`), supports multilingual language detection without fabricating missing dialogue, transcribes recorded voice notes, and outputs `transcript.json` + sequential `transcript.srt`.
- **Proxies, Media Catalog & Idempotent Orchestrator** (`src/revx/media/proxy_generator.py`, `src/revx/media/catalog.py`, `src/revx/media/analyzer.py`, `src/revx/service.py`, `src/revx/api/dashboard.py`):
  - Generates `720p` H.264 proxies (`h264_videotoolbox` with `libx264` fallback), `media_catalog.json`, `scene_index.json`, and `analysis_summary.json` under `03_WORKSPACE/`, cached idempotently.
  - Wired into `StudioService` (`INGESTED -> ANALYZING -> ANALYZED`) and exposed in the local dashboard with storyboard preview images and JSON APIs (`/api/job/{day_id}/analysis`, `/api/job/{day_id}/transcript`, `/api/job/{day_id}/contact-sheet/{n}`).

### Verification Evidence (Observed)
- `ruff check src tests`: **All checks passed** (0 errors).
- `pytest -v --tb=short`: **120 passed in 6.65s**, zero warnings, including [test_media_intelligence.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/unit/test_media_intelligence.py), [test_milestone3_analysis.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/integration/test_milestone3_analysis.py), and dashboard storyboard tests in [test_dashboard.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/unit/test_dashboard.py).

### Next Step
- **Milestone 4**: Implement `src/revx/agent/claude_editor.py` using the official authenticated `claude` CLI (`-p --output-format json --json-schema`), persistent channel identity & editorial memory configs (`config/*.yaml`), and structured `DAY_NNN_EDIT_PLAN.json` generation.

---

## Milestone 4: Claude Code CLI Integration, Editorial Identity & Structured Edit Plans

**Status**: Verified & Complete (2026-11-26)

### What Was Built
- **Permanent Channel & Editorial Configurations** (`config/*.yaml`, `src/revx/config/loader.py`):
  - Created `channel_identity.yaml` (`REVX NOMAD`), `camera_profile.yaml`, `editing_rules.yaml`, `audio_rules.yaml`, `color_profile.yaml`, and `export_profile.yaml`.
- **Summarized Editorial Memory** (`src/revx/agent/memory.py`):
  - `EditorialMemoryManager` maintains rolling hook history (`MAX_HOOK_HISTORY=14`), approved music styles, color/audio baselines, and user corrections in `editorial_memory.json` without storing unbounded conversation logs.
- **Official Claude Code CLI Planner** (`src/revx/agent/claude_editor.py`, `src/revx/models.py`):
  - Invokes the official `claude` binary (`-p`, `--output-format json`, `--json-schema`, `--tools Read`, `--allowedTools Read`, `--permission-mode dontAsk`, `--no-session-persistence`, `--strict-mcp-config`) without `--bare` or `ANTHROPIC_API_KEY`.
  - Validates structured `EditPlan` (`DAY_NNN_EDIT_PLAN.json`) via Pydantic + manifest/chronology checks (`source_order[i] <= source_order[i+1]`, ascending intra-clip timestamps, earliest opening footage, safe strings, approved local music assets).
  - Handles auth errors (`401` → `FAILED_CLAUDE`), usage/rate limits (`429` → `WAITING_FOR_CLAUDE_USAGE` preserving M1–M3 work), idempotent plan caching, and at most 1 automated plan-repair request.
- **Service & Dashboard Wiring** (`src/revx/service.py`, `src/revx/api/dashboard.py`, `src/revx/dashboard/templates/dashboard.html`):
  - Automated `ANALYZED -> CLAUDE_PLANNING -> VALIDATING_EDIT_PLAN -> PLAN_READY` pipeline and dashboard plan viewer (`GET /api/job/{day_id}/edit-plan`, `POST /job/{day_id}/plan` resume action).

### Verification Evidence (Observed)
- `ruff check src tests`: **All checks passed** (0 errors).
- `pytest -v --tb=short`: **131 passed in 7.06s**, including [test_claude_editor.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/unit/test_claude_editor.py), [test_milestone4_planning.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/integration/test_milestone4_planning.py), and dashboard edit-plan tests in [test_dashboard.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/unit/test_dashboard.py).

### Next Step
- **Milestone 5**: Dedicated chronological & asset-integrity edit-plan validator (`src/revx/agent/plan_validator.py`) with exhaustive timeline overlap, duration budget, frame-rate retiming eligibility, and repair-feedback diagnostics before rendering.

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
