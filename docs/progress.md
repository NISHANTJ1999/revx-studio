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
- **Milestone 5 & Milestone 6**: Chronological plan validator, deterministic timeline builder, DJI D-Log M color grading, audio mixing/ducking, Pillow subtitle/title overlay plates, thumbnail extraction, and 4K VideoToolbox FFmpeg rendering engine.

---

## Milestone 5 & Milestone 6: Plan Validator, Timeline Builder & FFmpeg 4K Rendering Engine

**Status**: Verified & Complete (2026-11-26)

### What Was Built
- **Chronological Plan Validator** (`src/revx/agent/plan_validator.py`):
  - Enforces matching `day_id`, immutable manifest version, strict non-decreasing `source_order`, ascending intra-clip `[start_time, end_time]` windows with zero overlap, earliest-footage opening guard, playback speed bounds `[0.4, 2.0]`, slow-mo FPS suitability checks, and approved local music file verification.
- **Timeline Execution Builder** (`src/revx/editor/timeline_builder.py`):
  - Produces deterministic `DAY_NNN_TIMELINE.json` mapping `EditPlan` + `SourceManifest` + `DayTranscript` + `05_ASSETS/` into final timeline coordinates (`crossfade` overlap accounting, dialogue subtitle cue projection, merged speech-ducking intervals, and strict `apply_dlog_m_lut=False` on Rec.709 clips).
- **M4 Hardware Benchmark & Official DJI LUT**:
  - Benchmarked M4 `h264_videotoolbox` (`35M`, `bt709`) vs `libx264` (`medium`, `crf=18`) on 6s `3840x2160` 30fps: `h264_videotoolbox` completed in **3.175s (1.89x realtime)** vs `libx264` **3.609s (1.66x realtime)**.
  - Downloaded official DJI Osmo Action 4 `DJI_Osmo_Action4_DLogM_to_Rec709.cube` (`1,042,315` bytes, `LUT_3D_SIZE 33`) onto `/Volumes/NISHANT/REVX_STUDIO/05_ASSETS/LUTS/` and verified with `ffmpeg -vf lut3d=...`.
- **FFmpeg Editing & Rendering Engine** (`src/revx/editor/{color_grading,audio_mixer,subtitle_renderer,thumbnail_generator,ffmpeg_engine}.py`):
  - Per-clip normalization supporting mixed 10-bit D-Log M + 8-bit Rec.709 + high-FPS slow-mo + silent/no-audio clips (synthesizing `anullsrc` cleanly).
  - Non-linear stitching (`cut`, `xfade`/`acrossfade`, boundary `dip_to_black`), local music mixing with automatic speech-interval ducking, EBU R128 `loudnorm` (`-14 LUFS`, `-1 dBTP`), Pillow transparent RGBA overlay plates (titles, subtitles, closing caption), `setparams` + `h264_metadata` Rec.709 VUI tagging for VideoToolbox (`libx264` fallback), `1080p` preview transcode, `.srt` output, and highlight JPEG thumbnail.
- **Coordinator & Dashboard Integration** (`src/revx/constants.py`, `src/revx/service.py`, `src/revx/api/dashboard.py`, `src/revx/dashboard/`):
  - Added `JobState.RENDERED`, automated `PLAN_READY -> RENDERING -> RENDERED` pipeline in `StudioService`, manual `POST /job/{day_id}/render` trigger, and `/api/job/{day_id}/{render-report,srt,thumbnail}` endpoints + UI summary card.

### Verification Evidence (Observed)
- `ruff check src tests`: **All checks passed** (0 errors).
- `pytest -v --tb=short`: **139 passed in 12.68s**, zero failures, including [test_milestone5_timeline.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/unit/test_milestone5_timeline.py), [test_milestone6_editor_units.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/unit/test_milestone6_editor_units.py), and real 4K VideoToolbox + 1080p Preview + LUT + Audio + Subtitle end-to-end rendering in [test_milestone6_rendering.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/integration/test_milestone6_rendering.py).

### Next Step
- **Milestone 7**: Technical quality control gate (`quality_control/validator.py`), macOS `osascript` completion/error notifications, `launchd` service install, and end-to-end review gating (`RENDERED -> QUALITY_CHECK -> READY_FOR_REVIEW`).

---

## Milestone 7: Technical Quality Control Gate, Notifications, Recovery & Launchd

**Status**: Verified & Complete (2026-11-26)

### What Was Built
- **Automated Quality Control Validator** (`src/revx/quality_control/validator.py`):
  - Single-pass FFmpeg + FFprobe + Pillow verification before promoting exports to `READY_FOR_REVIEW`: checks file & stream integrity (`FINAL` + `PREVIEW` + Thumbnail), target resolution & FPS, Rec.709 color tags (`bt709` space/primaries/transfer + `yuv420p`), duration & A/V sync drift, EBU R128 loudness/true-peak clipping (`ebur128`), unexpected prolonged black frames (`blackdetect`, cleanly excluding intentional tail fade-outs), unexpected dead silence (`silencedetect`), SRT timecode order/bounds, and `02_ORIGINALS/` file preservation.
  - Atomically writes `04_EXPORTS/DAY_NNN/METADATA/DAY_NNN_qc_report.json` on both pass and fail.
- **Native macOS & Discord Notifications** (`src/revx/notifications.py`, `src/revx/api/dashboard.py`, `src/revx/cli.py`):
  - Completion (`READY_FOR_REVIEW` with resolution/duration/loudness/export path fields), QC/stage errors (`02_ORIGINALS` safe), Claude usage-limit checkpoints, and SSD disconnection alerts via both `osascript` and rich Discord Webhook embeds (`discord_config.json` with `0600` perms / `REVX_DISCORD_WEBHOOK_URL` / dashboard setup form / `revx setup-discord`, with `REVX_DISABLE_NOTIFICATIONS=1` override supported).
- **Stage-Checkpoint Recovery & Dashboard Controls** (`src/revx/service.py`, `src/revx/api/dashboard.py`, `src/revx/dashboard/templates/dashboard.html`):
  - Added `StudioService.run_qc()` and checkpoint-aware `StudioService.resume_day()` honoring `MAX_STAGE_RETRIES=3` without repeating completed ingestion/analysis/planning stages, plus `GET /api/job/{day_id}/qc`, `POST /job/{day_id}/qc`, and `POST /job/{day_id}/resume`.
- **macOS `launchd` Service Installer & CLI** (`src/revx/launchd.py`, `src/revx/cli.py`, `scripts/{install,uninstall}-launchd.sh`):
  - Added `revx resume DAY_NNN`, `revx install-service [--load]`, and `revx uninstall-service [--unload]` with strict `plistlib` XML validation.

### Verification Evidence (Observed)
- `ruff check src tests`: **All checks passed** (0 errors).
- `pytest -v --tb=short`: **146 passed in 16.43s**, including [test_milestone7_qc_launchd_notify.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/unit/test_milestone7_qc_launchd_notify.py) (QC validator, macOS notifications, Discord webhook validation/masking/embed delivery & dashboard routes, launchd installer) and full M1→M7 pipeline + checkpoint recovery tests in [test_milestone7_qc_and_recovery.py](file:///Users/nishantjambhulkar/code/revx-studio/tests/integration/test_milestone7_qc_and_recovery.py).

### Next Step
- **Milestone 8**: End-to-end integration validation with real DJI Osmo Action 4 D-Log M camera footage on `/Volumes/NISHANT`.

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
