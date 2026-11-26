# REVX Studio — System Architecture

## Overview

REVX Studio is a local-first autonomous video production system for macOS Apple Silicon (M4) built to turn daily DJI Osmo Action 4 (4K, 10-bit D-Log M) motorcycle ride footage plus one short daily creative note into finished 4K Rec.709 vlogs without paid editing suites.

## Core Design Principles

1. **Local-First & Zero Cloud Media Processing**: All video analysis, proxy generation, transcription, FFmpeg rendering, color grading, and quality verification run locally on the Mac M4.
2. **External SSD Media Isolation**: Large video assets live exclusively under `<ExternalSSD>/REVX_STUDIO/`. Application state, SQLite database, config, cache, and logs stay on internal storage under `~/Library/Application Support/REVXStudio/`.
3. **Strict Volume Identity Verification**: `SSDManager` verifies external volumes via macOS `diskutil info -plist` (`Internal == False`, `os.path.ismount`, `VolumeUUID`/`DiskUUID`) plus an on-volume `.revx_volume.json` marker so an unmounted SSD is never mistaken for an empty directory.
4. **Immutable Originals & Chronological Integrity**: Original clips are never modified or deleted; chronological `source_order` is derived from camera recording timestamps -> sequential camera clip numbers -> ingestion manifest order, never filesystem `mtime`.
5. **Claude Code CLI Isolation**: Editorial intelligence (Milestone 4) runs in a single main invocation per day via the user's personally authenticated official `claude -p --output-format json --json-schema ...` CLI subprocess (`--tools ""`), returning structured JSON plans validated by Pydantic — never executable shell commands or arbitrary paths.

## Environment & Platform Baseline (Verified)

- **Host**: macOS `27.2.1` on Apple M4 (`228 GiB` internal disk, `72 GiB` available)
- **Python**: `3.14.3` via `uv 0.10.4`
- **FFmpeg / FFprobe**: `8.0.1` (`/opt/homebrew/bin/ffmpeg`, `/opt/homebrew/bin/ffprobe`) with `h264_videotoolbox`, `hevc_videotoolbox`, `lut3d`, `loudnorm`, `overlay`
  - *Platform Note*: Default Homebrew FFmpeg `8.0.1_4` does **not** include `drawtext` / `libass` (`subtitles`). Title cards and burned-in captions in Milestone 6 will either use rendered PNG/Pillow image overlays via `overlay` or `homebrew-ffmpeg/ffmpeg/ffmpeg` (`ffmpeg-full`).
- **Claude Code CLI**: `/Users/nishantjambhulkar/.local/bin/claude` (`2.1.185`), supporting `-p/--print`, `--output-format json`, and `--json-schema`.

## Storage Layout

### Internal Mac Storage (`~/Library/Application Support/REVXStudio/`)

```
REVXStudio/
├── database/revx_studio.db   # SQLite WAL production state & manifest
├── config/
│   ├── ssd_config.json       # Configured primary SSD UUID & marker ID
│   └── archive_config.json   # Optional long-term archive drive config
├── logs/revx_studio.log      # Rotating structured logs
├── cache/
├── recovery/
└── revx.pid                  # Single-instance process lock for start/stop
```

### External SSD (`<SSD>/REVX_STUDIO/`)

```
REVX_STUDIO/
├── .revx_volume.json         # Unique volume marker verified before every op
├── 01_INCOMING/              # Watched drop folder for raw camera MP4/MOV files
├── 02_ORIGINALS/DAY_NNN/     # Immutable chronologically ordered source clips
├── 03_WORKSPACE/
│   ├── PROXIES/
│   ├── FRAMES/
│   ├── TRANSCRIPTS/
│   ├── ANALYSIS/
│   └── EDIT_PLANS/
├── 04_EXPORTS/DAY_NNN/
│   ├── FINAL/
│   ├── PREVIEW/
│   ├── THUMBNAIL/
│   ├── CAPTIONS/
│   └── METADATA/
├── 05_ASSETS/
│   ├── LUTS/
│   ├── MUSIC/
│   ├── SOUND_EFFECTS/
│   └── BRANDING/
└── 06_ARCHIVE/
```

## Module Layout (`src/revx/`)

| Module | Milestone | Responsibility |
|---|---|---|
| `constants.py` | M1 | Paths, directory specs, state machine, storage thresholds |
| `models.py` | M1 | Pydantic models (`SSDInfo`, `IncomingFile`, `SourceClip`, `DailyJob`, `DashboardState`) |
| `logging_config.py` | M1 | Rotating file + console logging |
| `storage/ssd_manager.py` | M1 | External SSD & archive drive setup, `diskutil` + marker verification, capacity thresholds (`50 GB` warn, `20 GB` critical) |
| `storage/database.py` | M1 | SQLite WAL schema (`daily_jobs`, `incoming_files`, `source_clips`, `known_hashes`, `app_state`) |
| `storage/file_watcher.py` | M1 | `watchdog` observer on `01_INCOMING`, file-size stability checker, dotfile/temp filtering, SHA-256 helper |
| `service.py` | M1 | `StudioService` coordinator binding SSD monitor, file watcher, recovery flagging, and job lifecycle |
| `api/dashboard.py` | M1 | FastAPI local server (`127.0.0.1:8765`), health check, REST endpoints, Jinja2 UI + voice recording |
| `cli.py` | M1 | Single-command CLI (`start`, `stop`, `status`, `setup-ssd`, `setup-archive`, `diag`) |
| `media/ffprobe.py` | M2 | FFprobe video/audio/color metadata (`bit_depth`, `d_log_m` vs `rec709`), creation timestamps, DJI Action 4 filename parsing |
| `ingestion.py` | M2 | Batch validation, SHA-256 deduplication, UTC-safe chronological sorting, verified atomic copy to `02_ORIGINALS`, immutable `DAY_NNN_source_manifest.json` |
| `media/scene_detector.py` | M3 | PySceneDetect `ContentDetector` boundaries + defensive chunking/merging |
| `media/quality_analyzer.py` | M3 | OpenCV Laplacian sharpness and over/underexposure scoring |
| `media/frame_extractor.py` | M3 | Adaptive sharpest-midpoint sampling, clip/timestamp banner burn-in, conditional dense evidence |
| `media/contact_sheet.py` | M3 | 4×4 JPEG storyboard sheets (`contact_sheet_001.jpg`, ...) |
| `media/audio_extractor.py` | M3 | Safe FFmpeg 16 kHz mono WAV extraction for Whisper |
| `media/transcriber.py` | M3 | Local `faster-whisper` multilingual transcription, `transcript.json`, cumulative `transcript.srt` |
| `media/proxy_generator.py` | M3 | Compact 720p H.264 proxy clips (`h264_videotoolbox` / `libx264` fallback) |
| `media/catalog.py` | M3 | Structured `media_catalog.json` builder & highlight uncertainty scoring |
| `media/analyzer.py` | M3 | Idempotent `MediaAnalyzer` producing `analysis_summary.json` and workspace caches |
| `config/loader.py` | M4 | Loads permanent YAML configs (`config/*.yaml`) with optional user overrides |
| `agent/memory.py` | M4 | Summarized persistent editorial memory (`editorial_memory.json`) across 365 days |
| `agent/claude_editor.py` | M4 | Invokes official `claude -p --output-format json --json-schema` CLI, enforces max 1 repair retry, saves validated `DAY_NNN_EDIT_PLAN.json` |
| `notifications.py` | M7 | Native macOS `osascript` notifications |

## Production Job State Machine

```
FOOTAGE_DETECTED ─▶ WAITING_FOR_DAILY_NOTE ─▶ INGESTING ─▶ ANALYZING
        │                                                       │
        ▼                                                       ▼
PAUSED_SSD_DISCONNECTED ◀─────────────────────────────── CLAUDE_PLANNING
                                                                │
READY_FOR_REVIEW ◀─ QUALITY_CHECK ◀─ RENDERING ◀─ VALIDATING_EDIT_PLAN
```

Late-arriving files detected while an active job is in a frozen state (`INGESTING` through `QUALITY_CHECK`) are isolated in `incoming_files` with `status = 'RECOVERY_FLAGGED'` rather than mixed into the active day or prematurely starting a new day.
