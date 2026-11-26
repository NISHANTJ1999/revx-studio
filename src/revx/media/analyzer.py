"""Milestone 3 Local Media Intelligence orchestrator.

Generates the compact local analysis bundle for a production day:
  - media_catalog.json
  - scene_index.json
  - transcript.json
  - transcript.srt
  - contact_sheet_001.jpg, contact_sheet_002.jpg, ...
  - analysis_summary.json
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

from revx.constants import MAX_FRAMES_PER_CLIP, MAX_TOTAL_FRAMES_PER_DAY, JobState
from revx.media.catalog import build_media_catalog, score_highlight_candidates
from revx.media.contact_sheet import generate_contact_sheets
from revx.media.frame_extractor import (
    extract_dense_evidence_frames,
    extract_representative_frames,
)
from revx.media.proxy_generator import ProxyGenerationError, generate_proxy
from revx.media.quality_analyzer import summarize_clip_quality
from revx.media.scene_detector import detect_scenes
from revx.media.transcriber import Transcriber
from revx.models import (
    AnalysisSummary,
    ClipQualityReport,
    FrameSample,
    SceneIndex,
    SceneSegment,
    SourceClip,
    SourceManifest,
)
from revx.storage.database import RevxDatabase

logger = logging.getLogger("revx.media.analyzer")


class AnalysisError(Exception):
    """Raised when local media analysis fails."""


def _write_json_atomic(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


class MediaAnalyzer:
    """Runs idempotent local media intelligence on an ingested day's footage."""

    def __init__(
        self,
        db: RevxDatabase,
        workspace_dir: Path,
        transcriber: Optional[Transcriber] = None,
        generate_proxies: bool = True,
    ):
        self.db = db
        self.workspace_dir = workspace_dir
        self.transcriber = transcriber or Transcriber()
        self.generate_proxies = generate_proxies

    def get_analysis_dir(self, day_id: str) -> Path:
        return self.workspace_dir / "ANALYSIS" / day_id

    def get_frames_dir(self, day_id: str) -> Path:
        return self.workspace_dir / "FRAMES" / day_id

    def get_transcripts_dir(self, day_id: str) -> Path:
        return self.workspace_dir / "TRANSCRIPTS" / day_id

    def get_proxies_dir(self, day_id: str) -> Path:
        return self.workspace_dir / "PROXIES" / day_id

    def analyze_day(self, day_id: str) -> AnalysisSummary:
        """Analyze all ingested clips for day_id and cache structured artifacts."""
        analysis_dir = self.get_analysis_dir(day_id)
        summary_path = analysis_dir / "analysis_summary.json"

        # Idempotent cache check
        if summary_path.exists():
            try:
                existing = AnalysisSummary.model_validate(
                    json.loads(summary_path.read_text(encoding="utf-8"))
                )
                if Path(existing.media_catalog_path).exists() and Path(existing.transcript_path).exists():
                    logger.info("Using cached analysis summary for %s", day_id)
                    return existing
            except Exception:
                logger.warning("Corrupt cached summary for %s; re-running analysis", day_id)

        job = self.db.get_job(day_id)
        if not job:
            raise AnalysisError(f"Job not found: {day_id}")

        source_clips = self._load_source_clips(day_id)
        if not source_clips:
            raise AnalysisError(f"No ingested source clips found for {day_id}")

        self.db.update_job_state(day_id, JobState.ANALYZING)

        try:
            frames_dir = self.get_frames_dir(day_id)
            transcripts_dir = self.get_transcripts_dir(day_id)
            proxies_dir = self.get_proxies_dir(day_id)
            analysis_dir.mkdir(parents=True, exist_ok=True)

            # Adaptive per-clip frame cap so total day frames stay compact
            per_clip_budget = max(
                2,
                min(MAX_FRAMES_PER_CLIP, MAX_TOTAL_FRAMES_PER_DAY // max(1, len(source_clips))),
            )

            all_scenes: list[SceneSegment] = []
            scenes_by_clip: dict[str, list[SceneSegment]] = {}
            all_frames: list[FrameSample] = []
            frames_by_clip: dict[str, list[FrameSample]] = {}
            quality_by_clip: dict[str, ClipQualityReport] = {}
            proxies_by_clip: dict[str, Optional[str]] = {}
            quality_warnings: list[str] = []

            for clip in source_clips:
                scenes = detect_scenes(
                    video_path=clip.organized_path,
                    clip_id=clip.clip_id,
                    duration_seconds=clip.duration_seconds,
                )
                scenes_by_clip[clip.clip_id] = scenes
                all_scenes.extend(scenes)

                samples = extract_representative_frames(
                    video_path=clip.organized_path,
                    clip_id=clip.clip_id,
                    scenes=scenes,
                    output_dir=frames_dir,
                    max_frames_for_clip=per_clip_budget,
                )
                frames_by_clip[clip.clip_id] = samples
                all_frames.extend(samples)

                report = summarize_clip_quality(clip.clip_id, samples)
                quality_by_clip[clip.clip_id] = report
                if report.blur_status == "blurry":
                    quality_warnings.append(f"{clip.clip_id}: blurry footage (sharpness={report.avg_sharpness})")
                if report.exposure_status in ("overexposed", "underexposed"):
                    quality_warnings.append(f"{clip.clip_id}: {report.exposure_status}")

                proxy_path_str: Optional[str] = None
                if self.generate_proxies:
                    try:
                        proxy_out = proxies_dir / f"{clip.clip_id}_proxy.mp4"
                        generate_proxy(clip.organized_path, proxy_out)
                        proxy_path_str = str(proxy_out)
                    except ProxyGenerationError as exc:
                        logger.warning("Proxy skipped for %s: %s", clip.clip_id, exc)
                proxies_by_clip[clip.clip_id] = proxy_path_str

            # Transcription (clips + user voice note)
            voice_note_path = Path(job["voice_note_path"]) if job.get("voice_note_path") else None
            clip_dicts = [
                {
                    "clip_id": c.clip_id,
                    "organized_path": str(c.organized_path),
                    "duration_seconds": c.duration_seconds,
                }
                for c in source_clips
            ]
            day_transcript, srt_text = self.transcriber.transcribe_day_clips(
                day_id=day_id,
                clips=clip_dicts,
                transcript_dir=transcripts_dir,
                voice_note_path=voice_note_path,
            )

            # Persist voice note transcription back onto daily job if obtained
            if day_transcript.voice_note_text and (
                not job.get("creative_note")
                or "pending transcription" in (job.get("creative_note") or "").lower()
            ):
                self.db.set_creative_note(day_id, day_transcript.voice_note_text)

            transcripts_by_clip = {t.clip_id: t for t in day_transcript.clips}

            # Score highlight candidates & conditionally sample dense evidence ONLY where uncertain
            candidates, highlight_uncertain = score_highlight_candidates(
                source_clips=source_clips,
                scenes_by_clip=scenes_by_clip,
                quality_by_clip=quality_by_clip,
                transcripts_by_clip=transcripts_by_clip,
                creative_note=job.get("creative_note"),
                voice_note_text=day_transcript.voice_note_text,
            )

            if highlight_uncertain and candidates:
                clip_lookup = {c.clip_id: c for c in source_clips}
                for cand in candidates[:2]:
                    target_clip = clip_lookup.get(cand["clip_id"])
                    if target_clip and cand.get("scene_id"):
                        extra = extract_dense_evidence_frames(
                            video_path=target_clip.organized_path,
                            clip_id=target_clip.clip_id,
                            scene_id=cand["scene_id"],
                            start_time=cand["start_time"],
                            end_time=cand["end_time"],
                            output_dir=frames_dir,
                            sample_count=2,
                            start_index=len(frames_by_clip[target_clip.clip_id]) + 1,
                        )
                        frames_by_clip[target_clip.clip_id].extend(extra)
                        all_frames.extend(extra)

                # Keep chronological order for storyboard sheets
                clip_order = {c.clip_id: c.source_order for c in source_clips}
                all_frames.sort(key=lambda f: (clip_order.get(f.clip_id, 0), f.timestamp_seconds))

            # Build contact sheets
            sheet_paths = generate_contact_sheets(
                day_id=day_id,
                frames=all_frames,
                output_dir=frames_dir,
            )

            # Write scene_index.json
            scene_index = SceneIndex(
                day_id=day_id,
                total_scenes=len(all_scenes),
                scenes=all_scenes,
            )
            scene_index_path = analysis_dir / "scene_index.json"
            _write_json_atomic(scene_index_path, scene_index.model_dump_json(indent=2))

            # Write transcript.json and transcript.srt
            transcript_json_path = transcripts_dir / "transcript.json"
            transcript_srt_path = transcripts_dir / "transcript.srt"
            _write_json_atomic(transcript_json_path, day_transcript.model_dump_json(indent=2))
            transcript_srt_path.write_text(srt_text, encoding="utf-8")

            # Write media_catalog.json
            meta = self.db.get_job_metadata(day_id)
            catalog = build_media_catalog(
                day_id=day_id,
                source_clips=source_clips,
                scenes_by_clip=scenes_by_clip,
                frame_counts_by_clip={k: len(v) for k, v in frames_by_clip.items()},
                quality_by_clip=quality_by_clip,
                transcripts_by_clip=transcripts_by_clip,
                proxies_by_clip=proxies_by_clip,
                manifest_version=int(meta.get("manifest_version", 1)),
            )
            catalog_path = analysis_dir / "media_catalog.json"
            _write_json_atomic(catalog_path, catalog.model_dump_json(indent=2))

            # Write analysis_summary.json
            summary = AnalysisSummary(
                day_id=day_id,
                clip_count=len(source_clips),
                scene_count=len(all_scenes),
                frame_count=len(all_frames),
                contact_sheets=[str(p) for p in sheet_paths],
                speech_segment_count=day_transcript.total_speech_segments,
                detected_languages=day_transcript.detected_languages,
                highlight_uncertain=highlight_uncertain,
                highlight_candidates=candidates,
                quality_warnings=quality_warnings,
                media_catalog_path=str(catalog_path),
                scene_index_path=str(scene_index_path),
                transcript_path=str(transcript_json_path),
                transcript_srt_path=str(transcript_srt_path),
            )
            _write_json_atomic(summary_path, summary.model_dump_json(indent=2))

            self.db.update_job_metadata(
                day_id,
                {
                    "analysis_summary_path": str(summary_path),
                    "media_catalog_path": str(catalog_path),
                    "scene_index_path": str(scene_index_path),
                    "transcript_path": str(transcript_json_path),
                    "transcript_srt_path": str(transcript_srt_path),
                    "contact_sheets": [str(p) for p in sheet_paths],
                },
            )
            self.db.update_job_state(day_id, JobState.ANALYZED)
            logger.info(
                "Media analysis complete for %s: %d scenes, %d frames, %d contact sheets, %d speech segs",
                day_id,
                len(all_scenes),
                len(all_frames),
                len(sheet_paths),
                day_transcript.total_speech_segments,
            )
            return summary

        except Exception as exc:
            self.db.increment_retry(day_id)
            self.db.update_job_state(day_id, JobState.FAILED_ANALYSIS, str(exc))
            raise AnalysisError(f"Media analysis failed for {day_id}: {exc}") from exc

    def _load_source_clips(self, day_id: str) -> list[SourceClip]:
        """Load SourceClip objects from the day's immutable source_manifest.json or DB."""
        meta = self.db.get_job_metadata(day_id)
        manifest_path = meta.get("manifest_path")
        if manifest_path and Path(manifest_path).exists():
            data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            return SourceManifest.model_validate(data).clips

        db_clips = self.db.get_clips_for_day(day_id)
        results: list[SourceClip] = []
        for row in db_clips:
            extra = row.get("metadata", {})
            results.append(
                SourceClip(
                    clip_id=row["clip_id"],
                    day_id=row["day_id"],
                    source_order=row["source_order"],
                    original_filename=row["original_filename"],
                    original_path=Path(row["original_path"]),
                    organized_path=Path(row["organized_path"]),
                    sha256=row["sha256"],
                    size_bytes=extra.get("size_bytes", 0),
                    duration_seconds=row["duration_seconds"],
                    resolution=row["resolution"],
                    width=extra.get("width", 0),
                    height=extra.get("height", 0),
                    fps=row["fps"],
                    codec=row["codec"],
                    pix_fmt=extra.get("pix_fmt"),
                    bit_depth=extra.get("bit_depth", 8),
                    color_space=extra.get("color_space"),
                    color_transfer=extra.get("color_transfer"),
                    color_primaries=extra.get("color_primaries"),
                    color_profile=extra.get("color_profile", "unknown"),
                    audio_codec=row.get("audio_codec"),
                    audio_sample_rate=extra.get("audio_sample_rate"),
                    audio_channels=extra.get("audio_channels"),
                    order_source=extra.get("order_source", "manifest_order"),
                )
            )
        return results
