"""FFmpeg non-linear video rendering engine for REVX Studio (Milestone 6).

Executes a validated ExecutionTimeline against local SSD footage using:
  - Chronological segment trimming & speed retiming (0.4x - 2.0x)
  - Per-clip color grading (DJI D-Log M -> Rec.709 3D LUT ONLY for D-Log M clips)
  - Cut, crossfade (xfade/acrossfade), and smooth dip-to-black transitions
  - Audio priority mixing (spoken dialogue + motorcycle engine + ducked local music)
  - EBU R128 loudness normalization (-14 LUFS / -1 dBTP)
  - Pillow-rendered RGBA opening title, dialogue subtitle, and closing plates
  - macOS VideoToolbox H.264 hardware acceleration with automatic libx264 fallback
  - Final 4K MP4 + 1080p preview MP4 + SRT + highlight thumbnail + metadata reports
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from revx.config.loader import load_all_editorial_configs
from revx.constants import JobState
from revx.editor.audio_mixer import (
    build_loudnorm_filter,
    build_music_cue_filter_expr,
    build_segment_audio_filters,
    write_audio_mix_report,
)
from revx.editor.color_grading import build_color_filter_chain, rec709_output_flags
from revx.editor.subtitle_renderer import OverlayPlate, render_overlay_plates, write_final_srt
from revx.editor.thumbnail_generator import generate_thumbnail
from revx.editor.timeline_builder import ExecutionTimeline, ResolvedSegment, TimelineBuilder
from revx.models import DayTranscript, EditPlan, SourceManifest
from revx.storage.database import RevxDatabase
from revx.storage.ssd_manager import SSDManager

logger = logging.getLogger("revx.editor.ffmpeg")


class RenderError(RuntimeError):
    """Raised when timeline resolution or FFmpeg rendering fails."""


class RenderResult(BaseModel):
    """Structured summary of all artifacts created by a Milestone 6 render."""

    day_id: str
    timeline_path: Path
    final_video_path: Path
    preview_video_path: Path
    srt_path: Path
    thumbnail_path: Path
    audio_mix_report_path: Path
    description_path: Path
    render_report_path: Path
    encoder_used: str
    duration_seconds: float
    resolution: str
    fps: float
    file_size_bytes: int
    warnings: list[str] = Field(default_factory=list)


def _probe_stream_info(video_path: Path) -> tuple[float, int, int, str]:
    """Return (duration_seconds, width, height, codec_name) using ffprobe."""
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise RenderError(f"ffprobe failed on {video_path.name}: {res.stderr.strip()}")

    data = json.loads(res.stdout or "{}")
    fmt_dur = float(data.get("format", {}).get("duration") or 0.0)
    v_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "video"),
        {},
    )
    v_dur = float(v_stream.get("duration") or fmt_dur or 0.0)
    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    codec = str(v_stream.get("codec_name") or "unknown")
    return (v_dur if v_dur > 0 else fmt_dur), width, height, codec


def _run_ffmpeg(cmd: list[str], stage: str, timeout: int = 1800) -> None:
    """Execute an FFmpeg command cleanly without shell=True."""
    logger.debug("FFmpeg [%s]: %s", stage, " ".join(cmd))
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        tail = "\n".join((res.stderr or "").splitlines()[-25:])
        raise RenderError(f"FFmpeg {stage} failed (rc={res.returncode}):\n{tail}")


def _parse_resolution(resolution: str) -> tuple[int, int]:
    parts = resolution.lower().split("x")
    if len(parts) != 2:
        return 3840, 2160
    return int(parts[0]), int(parts[1])


class FFmpegEngine:
    """Renders validated REVX Studio timelines on local macOS Apple Silicon."""

    def __init__(
        self,
        db: RevxDatabase,
        ssd_manager: SSDManager,
        config_dir: Optional[Path] = None,
        prefer_videotoolbox: Optional[bool] = None,
    ):
        self.db = db
        self.ssd = ssd_manager
        self.config_dir = config_dir
        self.prefer_videotoolbox = prefer_videotoolbox

    def render_day(self, day_id: str) -> RenderResult:
        """Resolve ExecutionTimeline and render 4K Final + 1080p Preview + assets."""
        self.ssd.verify_ssd()
        assert self.ssd.workspace_dir is not None
        assert self.ssd.exports_dir is not None

        job = self.db.get_job(day_id)
        if not job:
            raise RenderError(f"Job not found: {day_id}")

        meta = self.db.get_job_metadata(day_id)
        manifest_path = Path(meta["manifest_path"]) if meta.get("manifest_path") else None
        plan_path = Path(meta["edit_plan_path"]) if meta.get("edit_plan_path") else None
        transcript_path = Path(meta["transcript_path"]) if meta.get("transcript_path") else None

        if not manifest_path or not manifest_path.exists():
            raise RenderError(f"Source manifest missing for {day_id}")
        if not plan_path or not plan_path.exists():
            raise RenderError(f"Edit plan missing for {day_id}")

        configs = load_all_editorial_configs(user_config_dir=self.config_dir)
        export_cfg = configs.get("export_profile", {})
        color_profile_cfg = configs.get("color_profile", {})
        audio_rules = configs.get("audio_rules", {})

        self.db.update_job_state(day_id, JobState.RENDERING)

        day_export_dir = self.ssd.ensure_day_export_dirs(day_id)
        final_dir = day_export_dir / "FINAL"
        preview_dir = day_export_dir / "PREVIEW"
        thumb_dir = day_export_dir / "THUMBNAIL"
        captions_dir = day_export_dir / "CAPTIONS"
        metadata_dir = day_export_dir / "METADATA"

        timeline_path = metadata_dir / f"{day_id}_TIMELINE.json"
        final_video_path = final_dir / f"{day_id}_FINAL.mp4"
        preview_video_path = preview_dir / f"{day_id}_PREVIEW_1080p.mp4"
        srt_path = captions_dir / f"{day_id}.srt"
        thumbnail_path = thumb_dir / f"{day_id}_THUMBNAIL.jpg"
        audio_report_path = metadata_dir / f"{day_id}_audio_mix_report.json"
        description_path = metadata_dir / f"{day_id}_description.txt"
        render_report_path = metadata_dir / f"{day_id}_render_report.json"

        work_dir = self.ssd.workspace_dir / "PROXIES" / day_id / "render_tmp"
        shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir(parents=True, exist_ok=True)

        warnings: list[str] = []

        try:
            manifest = SourceManifest.model_validate(
                json.loads(manifest_path.read_text(encoding="utf-8"))
            )
            plan = EditPlan.model_validate(
                json.loads(plan_path.read_text(encoding="utf-8"))
            )
            transcript = (
                DayTranscript.model_validate(
                    json.loads(transcript_path.read_text(encoding="utf-8"))
                )
                if transcript_path and transcript_path.exists()
                else None
            )

            builder = TimelineBuilder(assets_dir=self.ssd.assets_dir)
            timeline = builder.build(
                plan=plan,
                source_clips=manifest.clips,
                transcript=transcript,
                require_source_files_exist=True,
                save_path=timeline_path,
            )

            width, height = _parse_resolution(timeline.target_resolution)
            if timeline.lut_path is None and any(
                s.color_profile == "d_log_m" for s in timeline.segments
            ):
                warnings.append(
                    "No .cube LUT found in 05_ASSETS/LUTS/; D-Log M clips graded conservatively without LUT."
                )

            # Stage 1: Normalize each chronological segment to identical frame rate, size & audio spec
            seg_files: list[Path] = []
            seg_durations: list[float] = []
            for idx, seg in enumerate(timeline.segments):
                prev_seg = timeline.segments[idx - 1] if idx > 0 else None
                next_seg = timeline.segments[idx + 1] if idx + 1 < len(timeline.segments) else None
                norm_path = work_dir / f"seg_{seg.segment_index:04d}.mov"
                self._normalize_segment(
                    seg=seg,
                    prev_seg=prev_seg,
                    next_seg=next_seg,
                    timeline=timeline,
                    color_profile_cfg=color_profile_cfg,
                    width=width,
                    height=height,
                    output_path=norm_path,
                )
                actual_dur, _, _, _ = _probe_stream_info(norm_path)
                seg_files.append(norm_path)
                seg_durations.append(actual_dur if actual_dur > 0 else seg.output_duration)

            # Stage 2: Render RGBA overlay plates & standalone SRT
            write_final_srt(timeline, srt_path)
            plates = render_overlay_plates(
                timeline=timeline,
                work_dir=work_dir / "plates",
                width=width,
                height=height,
            )

            # Stage 3: Stitch segments, composite overlays, mix/duck audio, and encode Final MP4
            use_vt = (
                self.prefer_videotoolbox
                if self.prefer_videotoolbox is not None
                else bool(export_cfg.get("prefer_videotoolbox", True))
            )
            encoder_used = self._assemble_and_encode(
                timeline=timeline,
                seg_files=seg_files,
                seg_durations=seg_durations,
                plates=plates,
                width=width,
                height=height,
                audio_rules=audio_rules,
                export_cfg=export_cfg,
                prefer_videotoolbox=use_vt,
                output_mp4=final_video_path,
                warnings=warnings,
            )

            # Stage 4: Create 1080p review preview
            self._create_preview_mp4(
                final_mp4=final_video_path,
                preview_mp4=preview_video_path,
                target_resolution=timeline.target_resolution,
                prefer_videotoolbox=use_vt,
                warnings=warnings,
            )

            # Stage 5: Extract highlight thumbnail & write audio/editorial reports
            generate_thumbnail(
                rendered_video=final_video_path,
                timeline=timeline,
                output_jpg=thumbnail_path,
                add_badge=True,
            )
            write_audio_mix_report(timeline, audio_report_path, audio_rules=audio_rules)
            self._write_description_file(
                timeline=timeline,
                job_note=job.get("creative_note"),
                output_path=description_path,
            )

            final_dur, out_w, out_h, _ = _probe_stream_info(final_video_path)
            if not final_video_path.exists() or final_video_path.stat().st_size == 0:
                raise RenderError(f"Final MP4 output missing or empty: {final_video_path}")

            result = RenderResult(
                day_id=day_id,
                timeline_path=timeline_path,
                final_video_path=final_video_path,
                preview_video_path=preview_video_path,
                srt_path=srt_path,
                thumbnail_path=thumbnail_path,
                audio_mix_report_path=audio_report_path,
                description_path=description_path,
                render_report_path=render_report_path,
                encoder_used=encoder_used,
                duration_seconds=round(final_dur, 3),
                resolution=f"{out_w}x{out_h}",
                fps=timeline.target_fps,
                file_size_bytes=final_video_path.stat().st_size,
                warnings=warnings,
            )
            self._write_json_atomic(render_report_path, result.model_dump(mode="json"))

            self.db.set_export_path(day_id, str(final_video_path))
            self.db.update_job_metadata(
                day_id,
                {
                    "timeline_path": str(timeline_path),
                    "final_video_path": str(final_video_path),
                    "preview_video_path": str(preview_video_path),
                    "srt_path": str(srt_path),
                    "thumbnail_path": str(thumbnail_path),
                    "audio_mix_report_path": str(audio_report_path),
                    "description_path": str(description_path),
                    "render_report_path": str(render_report_path),
                    "encoder_used": encoder_used,
                },
            )
            self.db.update_job_state(day_id, JobState.RENDERED)
            logger.info(
                "Rendered %s (%s @ %.1ffps, %.2fs, %.1f MB via %s)",
                day_id,
                result.resolution,
                result.fps,
                result.duration_seconds,
                result.file_size_bytes / (1024 * 1024),
                encoder_used,
            )
            return result
        except Exception as exc:
            logger.exception("Rendering failed for %s", day_id)
            self.db.update_job_state(day_id, JobState.FAILED_RENDER, error_message=str(exc))
            self.db.increment_retry(day_id)
            raise RenderError(str(exc)) from exc
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _normalize_segment(
        self,
        seg: ResolvedSegment,
        prev_seg: Optional[ResolvedSegment],
        next_seg: Optional[ResolvedSegment],
        timeline: ExecutionTimeline,
        color_profile_cfg: dict,
        width: int,
        height: int,
        output_path: Path,
    ) -> None:
        """Trim, retime, color-grade, scale, and standardize A/V streams for one segment."""
        src_span = max(0.05, seg.source_out - seg.source_in)

        v_filters = [f"setpts=(PTS-STARTPTS)/{seg.playback_speed:.6f}"]
        v_filters.extend(
            build_color_filter_chain(
                apply_dlog_m_lut=seg.apply_dlog_m_lut,
                lut_path=timeline.lut_path,
                color_cfg=timeline.color_configuration,
                color_profile_cfg=color_profile_cfg,
            )
        )
        v_filters.extend(
            [
                f"scale={width}:{height}:force_original_aspect_ratio=decrease",
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
                "setsar=1",
                f"fps={timeline.target_fps:.3f}",
                "format=yuv420p",
            ]
        )

        a_filters: list[str] = ["asetpts=PTS-STARTPTS"]
        if seg.has_source_audio:
            a_filters.extend(build_segment_audio_filters(seg.audio_treatment, seg.playback_speed))
            a_filters.extend(["aresample=48000", "aformat=sample_fmts=fltp:channel_layouts=stereo"])

        # Apply non-overlapping dip_to_black fades at boundaries without altering timeline offsets
        if seg.transition_type == "dip_to_black" and seg.transition_duration >= 0.15 and prev_seg is not None:
            half_in = round(seg.transition_duration / 2.0, 3)
            v_filters.append(f"fade=t=in:st=0:d={half_in:.3f}")
            a_filters.append(f"afade=t=in:st=0:d={half_in:.3f}")

        if (
            next_seg is not None
            and next_seg.transition_type == "dip_to_black"
            and next_seg.transition_duration >= 0.15
        ):
            half_out = round(next_seg.transition_duration / 2.0, 3)
            fade_st = max(0.0, round(seg.output_duration - half_out, 3))
            v_filters.append(f"fade=t=out:st={fade_st:.3f}:d={half_out:.3f}")
            a_filters.append(f"afade=t=out:st={fade_st:.3f}:d={half_out:.3f}")

        v_filters.append(f"trim=duration={seg.output_duration:.3f}")
        v_filters.append("setpts=PTS-STARTPTS")
        a_filters.extend(
            [
                f"apad=whole_dur={seg.output_duration:.3f}",
                f"atrim=0:{seg.output_duration:.3f}",
                "asetpts=PTS-STARTPTS",
            ]
        )

        cmd: list[str] = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{seg.source_in:.3f}",
            "-t",
            f"{src_span:.3f}",
            "-i",
            str(seg.source_path),
        ]

        if seg.has_source_audio:
            filter_complex = (
                f"[0:v]{','.join(v_filters)}[vout];"
                f"[0:a]{','.join(a_filters)}[aout]"
            )
        else:
            cmd.extend(
                [
                    "-f",
                    "lavfi",
                    "-t",
                    f"{seg.output_duration:.3f}",
                    "-i",
                    "anullsrc=channel_layout=stereo:sample_rate=48000",
                ]
            )
            filter_complex = (
                f"[0:v]{','.join(v_filters)}[vout];"
                f"[1:a]{','.join(a_filters)}[aout]"
            )

        cmd.extend(
            [
                "-filter_complex",
                filter_complex,
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "10",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "pcm_s16le",
                "-ar",
                "48000",
                "-ac",
                "2",
                str(output_path),
            ]
        )
        _run_ffmpeg(cmd, stage=f"normalize segment {seg.segment_index}")

    def _build_stitch_filters(
        self,
        timeline: ExecutionTimeline,
        seg_durations: list[float],
    ) -> tuple[list[str], str, str, float]:
        """Stitch normalized segments via grouped concat and xfade/acrossfade boundaries."""
        if len(seg_durations) == 1:
            return (
                ["[0:v]null[v_stitched]", "[0:a]anull[a_stitched]"],
                "v_stitched",
                "a_stitched",
                seg_durations[0],
            )

        filters: list[str] = []
        v_cur = "0:v"
        a_cur = "0:a"
        cur_dur = seg_durations[0]
        step = 0

        idx = 1
        while idx < len(seg_durations):
            seg = timeline.segments[idx]
            td = seg.transition_duration
            is_xfade = seg.transition_type == "crossfade" and td >= 0.15

            if is_xfade:
                safe_td = min(td, max(0.0, cur_dur - 0.1), max(0.0, seg_durations[idx] - 0.1))
                if safe_td >= 0.15:
                    step += 1
                    v_next = f"vs{step}"
                    a_next = f"as{step}"
                    offset = max(0.0, round(cur_dur - safe_td, 3))
                    filters.append(
                        f"[{v_cur}][{idx}:v]xfade=transition=fade:duration={safe_td:.3f}:offset={offset:.3f}[{v_next}]"
                    )
                    filters.append(
                        f"[{a_cur}][{idx}:a]acrossfade=d={safe_td:.3f}:c1=tri:c2=tri[{a_next}]"
                    )
                    cur_dur = offset + seg_durations[idx]
                    v_cur, a_cur = v_next, a_next
                    idx += 1
                    continue

            # Batch consecutive non-crossfade segments into one concat node
            concat_inputs = [f"[{v_cur}][{a_cur}]"]
            batch_count = 1
            while idx < len(seg_durations):
                cur_seg = timeline.segments[idx]
                if cur_seg.transition_type == "crossfade" and cur_seg.transition_duration >= 0.15:
                    break
                concat_inputs.append(f"[{idx}:v][{idx}:a]")
                cur_dur += seg_durations[idx]
                batch_count += 1
                idx += 1

            step += 1
            v_next = f"vs{step}"
            a_next = f"as{step}"
            filters.append(
                f"{''.join(concat_inputs)}concat=n={batch_count}:v=1:a=1[{v_next}][{a_next}]"
            )
            v_cur, a_cur = v_next, a_next

        return filters, v_cur, a_cur, cur_dur

    def _assemble_and_encode(
        self,
        timeline: ExecutionTimeline,
        seg_files: list[Path],
        seg_durations: list[float],
        plates: list[OverlayPlate],
        width: int,
        height: int,
        audio_rules: dict,
        export_cfg: dict,
        prefer_videotoolbox: bool,
        output_mp4: Path,
        warnings: list[str],
    ) -> str:
        """Assemble stitched timeline, music ducking, overlays, and encode final MP4."""
        base_cmd: list[str] = ["ffmpeg", "-y"]
        for path in seg_files:
            base_cmd.extend(["-i", str(path)])
        for cue in timeline.music_cues:
            base_cmd.extend(["-i", str(cue.track_path)])
        for plate in plates:
            base_cmd.extend(["-i", str(plate.image_path)])

        filters, v_label, a_label, total_dur = self._build_stitch_filters(timeline, seg_durations)

        # Video overlays (titles, subtitles, closing caption)
        overlay_offset = len(seg_files) + len(timeline.music_cues)
        for p_idx, plate in enumerate(plates):
            in_idx = overlay_offset + p_idx
            next_v = f"vov{p_idx}"
            filters.append(
                f"[{v_label}][{in_idx}:v]overlay=0:0:enable='between(t,{plate.start_time:.3f},{plate.end_time:.3f})'[{next_v}]"
            )
            v_label = next_v

        # Ending fade-out + explicit Rec.709 frame tags before encode
        fade_out_sec = min(
            float(timeline.ending_configuration.fade_out_seconds),
            max(0.0, total_dur * 0.4),
        )
        fade_start = max(0.0, round(total_dur - fade_out_sec, 3))
        setparams_bt709 = (
            "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv,format=yuv420p"
        )
        if fade_out_sec >= 0.25:
            filters.append(
                f"[{v_label}]fade=t=out:st={fade_start:.3f}:d={fade_out_sec:.3f},{setparams_bt709}[v_final]"
            )
        else:
            filters.append(f"[{v_label}]{setparams_bt709}[v_final]")

        # Audio standardization + local music mixing with speech ducking + loudness norm
        filters.append(
            f"[{a_label}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a_base]"
        )
        a_mix_in = "a_base"
        if timeline.music_cues:
            duck_offset_db = float(audio_rules.get("dialogue_duck_music_db", -12.0))
            if duck_offset_db > 0:
                duck_offset_db = -duck_offset_db
            mix_inputs = ["[a_base]"]
            music_offset = len(seg_files)
            for m_idx, cue in enumerate(timeline.music_cues):
                mc_label = f"mc{m_idx}"
                filters.append(
                    build_music_cue_filter_expr(
                        cue=cue,
                        input_label=f"{music_offset + m_idx}:a",
                        output_label=mc_label,
                        speech_intervals=timeline.speech_intervals,
                        duck_offset_db=duck_offset_db,
                    )
                )
                mix_inputs.append(f"[{mc_label}]")
            filters.append(
                f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:normalize=0[a_mixed]"
            )
            a_mix_in = "a_mixed"

        audio_tail: list[str] = []
        if fade_out_sec >= 0.25:
            audio_tail.append(f"afade=t=out:st={fade_start:.3f}:d={fade_out_sec:.3f}")
        audio_tail.append(
            build_loudnorm_filter(
                target_lufs=float(audio_rules.get("target_integrated_lufs", -14.0)),
                target_tp=float(audio_rules.get("target_true_peak_db", -1.0)),
            )
        )
        filters.append(f"[{a_mix_in}]{','.join(audio_tail)}[a_final]")

        filter_script_path = output_mp4.parent / f".{output_mp4.stem}_filtergraph.txt"
        filter_script_path.write_text(";\n".join(filters), encoding="utf-8")

        audio_codec = str(export_cfg.get("audio_codec", "aac"))
        audio_sample_rate = int(export_cfg.get("audio_sample_rate", 48000))
        audio_bitrate = str(export_cfg.get("audio_bitrate", "256k"))
        bitrate_4k = "35M" if width >= 3840 else "14M"

        encoders_to_try = (
            [("h264_videotoolbox", ["-c:v", "h264_videotoolbox", "-b:v", bitrate_4k, "-profile:v", "high"]), ("libx264", ["-c:v", "libx264", "-preset", "medium", "-crf", "18"])]
            if prefer_videotoolbox
            else [("libx264", ["-c:v", "libx264", "-preset", "medium", "-crf", "18"])]
        )

        last_err: Optional[Exception] = None
        try:
            for enc_name, v_enc_flags in encoders_to_try:
                cmd = [
                    *base_cmd,
                    "-filter_complex_script",
                    str(filter_script_path),
                    "-map",
                    "[v_final]",
                    "-map",
                    "[a_final]",
                    *v_enc_flags,
                    "-pix_fmt",
                    "yuv420p",
                    *rec709_output_flags(),
                    "-c:a",
                    audio_codec,
                    "-b:a",
                    audio_bitrate,
                    "-ar",
                    str(audio_sample_rate),
                    "-ac",
                    "2",
                    "-movflags",
                    "+faststart",
                    str(output_mp4),
                ]
                try:
                    _run_ffmpeg(cmd, stage=f"final encode ({enc_name})")
                    if enc_name == "libx264" and prefer_videotoolbox:
                        warnings.append("VideoToolbox unavailable during encode; fell back to libx264.")
                    return enc_name
                except RenderError as exc:
                    last_err = exc
                    logger.warning("Encoder %s failed: %s", enc_name, exc)
            raise last_err or RenderError("All encoders failed")
        finally:
            filter_script_path.unlink(missing_ok=True)

    def _create_preview_mp4(
        self,
        final_mp4: Path,
        preview_mp4: Path,
        target_resolution: str,
        prefer_videotoolbox: bool,
        warnings: list[str],
    ) -> None:
        """Create a lighter 1920x1080 review MP4 from FINAL output."""
        if target_resolution == "1920x1080":
            shutil.copy2(final_mp4, preview_mp4)
            return

        encoders_to_try = (
            [("h264_videotoolbox", ["-c:v", "h264_videotoolbox", "-b:v", "10M"]), ("libx264", ["-c:v", "libx264", "-preset", "fast", "-crf", "22"])]
            if prefer_videotoolbox
            else [("libx264", ["-c:v", "libx264", "-preset", "fast", "-crf", "22"])]
        )
        last_err: Optional[Exception] = None
        for enc_name, v_flags in encoders_to_try:
            cmd = [
                "ffmpeg",
                "-y",
                "-i",
                str(final_mp4),
                "-vf",
                "scale=1920:1080:flags=bicubic,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv,format=yuv420p",
                *v_flags,
                *rec709_output_flags(),
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                str(preview_mp4),
            ]
            try:
                _run_ffmpeg(cmd, stage=f"1080p preview ({enc_name})")
                return
            except RenderError as exc:
                last_err = exc
                logger.warning("Preview encoder %s failed: %s", enc_name, exc)
        if last_err:
            warnings.append(f"Preview encode fallback failed: {last_err}")
            raise last_err

    @staticmethod
    def _write_description_file(
        timeline: ExecutionTimeline,
        job_note: Optional[str],
        output_path: Path,
    ) -> None:
        """Write local human-readable vlog description and music credit notes."""
        lines = [
            f"REVX NOMAD — {timeline.day_id}",
            f"Title: {timeline.title_configuration.opening_title}",
            "",
            "Story Summary:",
            timeline.story_summary,
            "",
            f"Main Highlight: {timeline.main_highlight}",
            f"Output Spec: {timeline.target_resolution} @ {timeline.target_fps}fps ({timeline.total_duration:.1f}s) | Rec.709",
        ]
        if job_note:
            lines.extend(["", "Rider Daily Brief:", job_note])
        if timeline.music_cues:
            lines.extend(["", "Local Music Cues:"])
            for cue in timeline.music_cues:
                lines.append(
                    f"- {cue.track_filename} ({cue.start_timeline_seconds:.1f}s -> {cue.end_timeline_seconds:.1f}s)"
                )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    @staticmethod
    def _write_json_atomic(output_path: Path, payload: dict) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, output_path)
