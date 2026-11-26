# REVX Studio — Implementation Plan

## Roadmap Across Milestones

| Milestone | Scope | Status |
|---|---|---|
| **Milestone 1** | Project foundation, SSD detection & verification, folder structure, SQLite schema, file watcher, local dashboard, CLI lifecycle (`start`/`stop`/`status`/`diag`), Milestone 1 unit + integration tests | **Completed & Verified** |
| **Milestone 2** | Full automatic ingestion trigger on daily brief freeze, FFprobe metadata enrichment (color profile, bit depth, audio channels/sample rate, DJI Action 4 filenames), immutable `DAY_NNN_source_manifest.json`, timezone-safe chronological sorting, controlled recovery workflow for late files | **Completed & Verified** |
| **Milestone 3** | PySceneDetect scene boundaries + defensive chunking, adaptive sharpest-midpoint frame extraction & 4×4 JPEG contact sheets with clip/timestamp burn-in, OpenCV blur/exposure scoring, audio extraction, local `faster-whisper` multilingual transcription (`transcript.json` + `.srt` + voice notes), `720p` proxies, `media_catalog.json`, `analysis_summary.json` | **Completed & Verified** |
| **Milestone 4** | `agent/claude_editor.py` via official `claude -p --output-format json --json-schema` CLI, permanent YAML configs (`config/*.yaml`), summarized `EditorialMemoryManager`, structured `DAY_NNN_EDIT_PLAN.json` generation, auth/usage-limit checkpointing, dashboard plan viewer & resume button | **Completed & Verified** |
| **Milestone 5** | Chronological order validator (`agent/plan_validator.py`), timeline execution builder (`editor/timeline_builder.py`), `DAY_NNN_TIMELINE.json`, crossfade/ducking/subtitle coordinate mapping, asset & path safety checks | **Completed & Verified** |
| **Milestone 6** | FFmpeg non-linear rendering engine (`ffmpeg_engine.py`, `color_grading.py`, `audio_mixer.py`, `subtitle_renderer.py`, `thumbnail_generator.py`), official DJI D-Log M -> Rec.709 3D LUT + VideoToolbox M4 benchmark (`1.89x` realtime), 4K render + 1080p preview + SRT + highlight thumbnail | **Completed & Verified** |
| **Milestone 7** | `quality_control/validator.py` (duration, FPS, resolution, Rec.709, EBU R128 loudness, black frames, silence intervals, SRT check, originals safety), macOS `osascript` notifications, failure isolation, stage-checkpoint resume (`revx resume` & dashboard), `launchd` service install/uninstall | **Completed & Verified** |
| **Milestone 8** | End-to-end integration test with real DJI Osmo Action 4 D-Log M footage | Pending |
| **Milestone 9** | 7-day reliability test, storage cleanup guidance, archive drive transfer automation | Pending |

## Milestone 1 Acceptance Criteria (Verified)

1. Internal Mac App Support directories (`database`, `config`, `logs`, `cache`, `recovery`) auto-created.
2. External SSD verified via `diskutil` + `.revx_volume.json` marker; unmounted/internal/wrong-UUID paths rejected.
3. Full `REVX_STUDIO` directory hierarchy created on SSD plus per-day `04_EXPORTS/DAY_NNN/{FINAL,PREVIEW,THUMBNAIL,CAPTIONS,METADATA}`.
4. `FootageWatcher` detects MP4/MOV drops (including `on_moved` and pre-existing startup files), ignores `.DS_Store`/`._*`/`.part` and 0-byte placeholders, and waits for file size stability.
5. `StudioService` creates sequential `DAY_001`, `DAY_002`, ... jobs in SQLite, prevents duplicate jobs per day, flags late files during frozen jobs as `RECOVERY_FLAGGED`, and pauses on critical disk space (`<20 GB`) or SSD disconnect.
6. Local dashboard at `http://127.0.0.1:8765` exposes status, SSD capacity, incoming count, error/recovery banners, export path, creative text brief, and in-browser microphone voice recording.
