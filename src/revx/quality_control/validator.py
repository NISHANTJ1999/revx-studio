"""Technical Quality Control (QC) validator for REVX Studio exports (Milestone 7).

Verifies rendered FINAL/PREVIEW exports before marking a daily job READY_FOR_REVIEW:
  - Container & stream integrity (FINAL MP4, 1080p PREVIEW MP4, Thumbnail JPEG)
  - Exact output resolution, FPS, Rec.709 color tags, and A/V sync drift
  - EBU R128 integrated loudness (LUFS) & true peak clipping check
  - Unexpected prolonged black frames (excluding intentional closing fade-outs)
  - Unexpected prolonged dead silence (excluding explicit mute segments / tail fades)
  - Timeline-aligned SRT caption validation & monotonic timestamps
  - Immutable original footage safety verification in 02_ORIGINALS/
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Literal, Optional

from PIL import Image
from pydantic import BaseModel, Field

from revx.config.loader import load_all_editorial_configs
from revx.constants import JobState
from revx.editor.timeline_builder import ExecutionTimeline
from revx.models import SourceManifest
from revx.storage.database import RevxDatabase
from revx.storage.ssd_manager import SSDManager

logger = logging.getLogger("revx.qc")

_EBUR128_I_RE = re.compile(r"Integrated loudness:\s*\n\s*I:\s*([-+]?\d+(?:\.\d+)?|-inf)\s*LUFS")
_EBUR128_TP_RE = re.compile(r"True peak:\s*\n\s*Peak:\s*([-+]?\d+(?:\.\d+)?|-inf)\s*dBFS")
_BLACKDETECT_RE = re.compile(
    r"black_start:(?P<start>\d+(?:\.\d+)?)\s+black_end:(?P<end>\d+(?:\.\d+)?)\s+black_duration:(?P<dur>\d+(?:\.\d+)?)"
)
_SILENCE_START_RE = re.compile(r"silence_start:\s*(?P<start>-?\d+(?:\.\d+)?)")
_SILENCE_END_RE = re.compile(
    r"silence_end:\s*(?P<end>\d+(?:\.\d+)?)\s*\|\s*silence_duration:\s*(?P<dur>\d+(?:\.\d+)?)"
)
_SRT_TIME_RE = re.compile(
    r"(?P<sh>\d{2}):(?P<sm>\d{2}):(?P<ss>\d{2}),(?P<sms>\d{3})\s*-->\s*"
    r"(?P<eh>\d{2}):(?P<em>\d{2}):(?P<es>\d{2}),(?P<ems>\d{3})"
)


class QualityControlError(RuntimeError):
    """Raised when one or more technical quality control checks fail."""

    def __init__(self, message: str, report: Optional[QualityControlReport] = None):
        super().__init__(message)
        self.report = report


class QCCheckItem(BaseModel):
    """Result of an individual QC inspection check."""

    name: str
    passed: bool
    severity: Literal["pass", "warning", "fail"]
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class QualityControlReport(BaseModel):
    """Structured technical verification report written to 04_EXPORTS/DAY_NNN/METADATA/."""

    day_id: str
    passed: bool
    final_video_path: Path
    preview_video_path: Path
    srt_path: Optional[Path] = None
    thumbnail_path: Optional[Path] = None
    actual_duration_seconds: float = 0.0
    expected_duration_seconds: float = 0.0
    actual_resolution: str = "0x0"
    actual_fps: float = 0.0
    integrated_lufs: Optional[float] = None
    true_peak_dbfs: Optional[float] = None
    black_intervals: list[dict[str, float]] = Field(default_factory=list)
    unexpected_black_intervals: list[dict[str, float]] = Field(default_factory=list)
    silence_intervals: list[dict[str, float]] = Field(default_factory=list)
    unexpected_silence_intervals: list[dict[str, float]] = Field(default_factory=list)
    checks: list[QCCheckItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    report_path: Optional[Path] = None


def _parse_fps(rate_str: Optional[str]) -> float:
    if not rate_str or "/" not in rate_str:
        try:
            return float(rate_str or 0.0)
        except ValueError:
            return 0.0
    num_s, den_s = rate_str.split("/", 1)
    try:
        num, den = float(num_s), float(den_s)
        return round(num / den, 3) if den else 0.0
    except ValueError:
        return 0.0


def _ffprobe_media(path: Path) -> dict[str, Any]:
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise QualityControlError(f"ffprobe failed on {path.name}: {res.stderr.strip()}")
    return json.loads(res.stdout or "{}")


def _srt_to_seconds(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt_timecodes(srt_text: str) -> list[tuple[float, float]]:
    """Extract (start_seconds, end_seconds) pairs from SRT subtitle text."""
    cues: list[tuple[float, float]] = []
    for m in _SRT_TIME_RE.finditer(srt_text):
        start = _srt_to_seconds(m.group("sh"), m.group("sm"), m.group("ss"), m.group("sms"))
        end = _srt_to_seconds(m.group("eh"), m.group("em"), m.group("es"), m.group("ems"))
        cues.append((round(start, 3), round(end, 3)))
    return cues


def analyze_ffmpeg_qc_signals(
    video_path: Path,
    black_min_dur: float = 1.5,
    silence_min_dur: float = 2.5,
    silence_noise_db: float = -55.0,
) -> dict[str, Any]:
    """Run one combined FFmpeg pass to measure EBU R128 loudness, black frames, and silence."""
    res = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "info",
            "-i",
            str(video_path),
            "-vf",
            f"blackdetect=d={black_min_dur:.2f}:pix_th=0.10",
            "-af",
            f"silencedetect=noise={silence_noise_db:.1f}dB:d={silence_min_dur:.2f},ebur128=peak=true",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=900,
    )
    if res.returncode != 0:
        tail = "\n".join((res.stderr or "").splitlines()[-20:])
        raise QualityControlError(f"FFmpeg QC inspection pass failed: {tail}")

    stderr = res.stderr or ""
    return parse_qc_stderr(stderr)


def parse_qc_stderr(stderr: str) -> dict[str, Any]:
    """Parse FFmpeg blackdetect, silencedetect, and ebur128 summary metrics from stderr."""
    i_match = _EBUR128_I_RE.search(stderr)
    tp_match = _EBUR128_TP_RE.search(stderr)

    def _to_float(raw: Optional[str]) -> Optional[float]:
        if raw is None:
            return None
        if raw == "-inf":
            return -70.0
        return float(raw)

    lufs = _to_float(i_match.group(1) if i_match else None)
    tp = _to_float(tp_match.group(1) if tp_match else None)

    black_intervals = [
        {
            "start": float(m.group("start")),
            "end": float(m.group("end")),
            "duration": float(m.group("dur")),
        }
        for m in _BLACKDETECT_RE.finditer(stderr)
    ]

    silence_intervals: list[dict[str, float]] = []
    open_start: Optional[float] = None
    for line in stderr.splitlines():
        ms = _SILENCE_START_RE.search(line)
        if ms:
            open_start = max(0.0, float(ms.group("start")))
            continue
        me = _SILENCE_END_RE.search(line)
        if me:
            end_val = float(me.group("end"))
            dur_val = float(me.group("dur"))
            start_val = open_start if open_start is not None else max(0.0, round(end_val - dur_val, 3))
            silence_intervals.append(
                {"start": round(start_val, 3), "end": round(end_val, 3), "duration": round(dur_val, 3)}
            )
            open_start = None
    if open_start is not None:
        silence_intervals.append({"start": round(open_start, 3), "end": -1.0, "duration": -1.0})

    return {
        "integrated_lufs": lufs,
        "true_peak_dbfs": tp,
        "black_intervals": black_intervals,
        "silence_intervals": silence_intervals,
    }


class QualityControlValidator:
    """Validates rendered daily vlogs before promoting jobs to READY_FOR_REVIEW."""

    def __init__(
        self,
        db: RevxDatabase,
        ssd_manager: SSDManager,
        config_dir: Optional[Path] = None,
    ):
        self.db = db
        self.ssd = ssd_manager
        self.config_dir = config_dir

    def validate_day(self, day_id: str, raise_on_fail: bool = True) -> QualityControlReport:
        """Run full technical QC checks on DAY_NNN exports and persist job status."""
        self.ssd.verify_ssd()
        job = self.db.get_job(day_id)
        if not job:
            raise QualityControlError(f"Job not found: {day_id}")

        meta = self.db.get_job_metadata(day_id)
        final_path = Path(meta["final_video_path"]) if meta.get("final_video_path") else None
        preview_path = Path(meta["preview_video_path"]) if meta.get("preview_video_path") else None
        srt_path = Path(meta["srt_path"]) if meta.get("srt_path") else None
        thumb_path = Path(meta["thumbnail_path"]) if meta.get("thumbnail_path") else None
        timeline_path = Path(meta["timeline_path"]) if meta.get("timeline_path") else None
        manifest_path = Path(meta["manifest_path"]) if meta.get("manifest_path") else None

        if not timeline_path or not timeline_path.exists():
            err = f"Execution timeline missing for {day_id}"
            self.db.update_job_state(day_id, JobState.FAILED_QC, error_message=err)
            self.db.increment_retry(day_id)
            raise QualityControlError(err)

        self.db.update_job_state(day_id, JobState.QUALITY_CHECK)

        timeline = ExecutionTimeline.model_validate(
            json.loads(timeline_path.read_text(encoding="utf-8"))
        )
        manifest = (
            SourceManifest.model_validate(json.loads(manifest_path.read_text(encoding="utf-8")))
            if manifest_path and manifest_path.exists()
            else None
        )

        configs = load_all_editorial_configs(user_config_dir=self.config_dir)
        export_cfg = configs.get("export_profile", {})
        day_export_dir = self.ssd.ensure_day_export_dirs(day_id)
        qc_report_path = day_export_dir / "METADATA" / f"{day_id}_qc_report.json"

        report = self.evaluate_artifacts(
            timeline=timeline,
            final_video_path=final_path or (day_export_dir / "FINAL" / f"{day_id}_FINAL.mp4"),
            preview_video_path=preview_path or (day_export_dir / "PREVIEW" / f"{day_id}_PREVIEW_1080p.mp4"),
            srt_path=srt_path,
            thumbnail_path=thumb_path,
            manifest=manifest,
            expected_preview_resolution=str(export_cfg.get("preview_resolution", "1920x1080")),
            report_path=qc_report_path,
        )
        self._write_report_atomic(qc_report_path, report)

        self.db.update_job_metadata(day_id, {"qc_report_path": str(qc_report_path)})

        if report.passed:
            self.db.update_job_state(day_id, JobState.READY_FOR_REVIEW, error_message=None)
            logger.info(
                "QC PASSED for %s (%s @ %.1ffps, %.2fs, I=%s LUFS)",
                day_id,
                report.actual_resolution,
                report.actual_fps,
                report.actual_duration_seconds,
                report.integrated_lufs,
            )
            return report

        fail_summary = "; ".join(report.failures)
        self.db.update_job_state(day_id, JobState.FAILED_QC, error_message=fail_summary)
        self.db.increment_retry(day_id)
        logger.error("QC FAILED for %s: %s", day_id, fail_summary)
        if raise_on_fail:
            raise QualityControlError(fail_summary, report=report)
        return report

    def evaluate_artifacts(
        self,
        timeline: ExecutionTimeline,
        final_video_path: Path,
        preview_video_path: Path,
        srt_path: Optional[Path] = None,
        thumbnail_path: Optional[Path] = None,
        manifest: Optional[SourceManifest] = None,
        expected_preview_resolution: str = "1920x1080",
        report_path: Optional[Path] = None,
    ) -> QualityControlReport:
        """Evaluate rendered files against technical quality gates."""
        checks: list[QCCheckItem] = []
        warnings: list[str] = []
        failures: list[str] = []

        def _record(item: QCCheckItem) -> None:
            checks.append(item)
            if item.severity == "fail":
                failures.append(item.message)
            elif item.severity == "warning":
                warnings.append(item.message)

        # 1. File integrity check
        missing = []
        if not final_video_path.exists() or final_video_path.stat().st_size == 0:
            missing.append(f"Final video missing/empty: {final_video_path}")
        if not preview_video_path.exists() or preview_video_path.stat().st_size == 0:
            missing.append(f"Preview video missing/empty: {preview_video_path}")
        if thumbnail_path is not None:
            if not thumbnail_path.exists() or thumbnail_path.stat().st_size == 0:
                missing.append(f"Thumbnail missing/empty: {thumbnail_path}")
            else:
                try:
                    with Image.open(thumbnail_path) as img:
                        img.verify()
                except Exception as exc:
                    missing.append(f"Corrupt thumbnail JPEG: {exc}")

        if missing:
            _record(
                QCCheckItem(
                    name="file_integrity",
                    passed=False,
                    severity="fail",
                    message="; ".join(missing),
                )
            )
            return QualityControlReport(
                day_id=timeline.day_id,
                passed=False,
                final_video_path=final_video_path,
                preview_video_path=preview_video_path,
                srt_path=srt_path,
                thumbnail_path=thumbnail_path,
                expected_duration_seconds=timeline.total_duration,
                checks=checks,
                warnings=warnings,
                failures=failures,
                report_path=report_path,
            )

        _record(
            QCCheckItem(
                name="file_integrity",
                passed=True,
                severity="pass",
                message="Final MP4, Preview MP4, and Thumbnail verified non-empty.",
            )
        )

        # Probe streams
        final_probe = _ffprobe_media(final_video_path)
        preview_probe = _ffprobe_media(preview_video_path)
        fv = next((s for s in final_probe.get("streams", []) if s.get("codec_type") == "video"), None)
        fa = next((s for s in final_probe.get("streams", []) if s.get("codec_type") == "audio"), None)
        pv = next((s for s in preview_probe.get("streams", []) if s.get("codec_type") == "video"), None)

        if fv is None or fa is None or pv is None:
            _record(
                QCCheckItem(
                    name="stream_presence",
                    passed=False,
                    severity="fail",
                    message="Required video or audio stream missing from exported MP4.",
                )
            )
            return QualityControlReport(
                day_id=timeline.day_id,
                passed=False,
                final_video_path=final_video_path,
                preview_video_path=preview_video_path,
                srt_path=srt_path,
                thumbnail_path=thumbnail_path,
                expected_duration_seconds=timeline.total_duration,
                checks=checks,
                warnings=warnings,
                failures=failures,
                report_path=report_path,
            )

        actual_res = f"{int(fv.get('width', 0))}x{int(fv.get('height', 0))}"
        preview_res = f"{int(pv.get('width', 0))}x{int(pv.get('height', 0))}"
        actual_fps = _parse_fps(fv.get("avg_frame_rate") or fv.get("r_frame_rate"))
        v_dur = float(fv.get("duration") or final_probe.get("format", {}).get("duration") or 0.0)
        a_dur = float(fa.get("duration") or v_dur)
        actual_dur = float(final_probe.get("format", {}).get("duration") or v_dur)

        # 2. Resolution & FPS
        res_ok = actual_res == timeline.target_resolution and preview_res == expected_preview_resolution
        fps_ok = abs(actual_fps - timeline.target_fps) <= 0.6
        if res_ok and fps_ok:
            _record(
                QCCheckItem(
                    name="resolution_and_fps",
                    passed=True,
                    severity="pass",
                    message=f"Final {actual_res} @ {actual_fps}fps & Preview {preview_res} verified.",
                )
            )
        else:
            _record(
                QCCheckItem(
                    name="resolution_and_fps",
                    passed=False,
                    severity="fail",
                    message=(
                        f"Spec mismatch: got Final {actual_res}@{actual_fps}fps / Preview {preview_res}, "
                        f"expected {timeline.target_resolution}@{timeline.target_fps}fps / {expected_preview_resolution}"
                    ),
                )
            )

        # 3. Rec.709 color consistency
        c_space = fv.get("color_space")
        c_prim = fv.get("color_primaries")
        c_trc = fv.get("color_transfer")
        pix_fmt = fv.get("pix_fmt")
        if c_space == "bt709" and c_prim == "bt709" and c_trc == "bt709" and pix_fmt == "yuv420p":
            _record(
                QCCheckItem(
                    name="rec709_color",
                    passed=True,
                    severity="pass",
                    message="Rec.709 color space, primaries, transfer, and yuv420p verified.",
                )
            )
        else:
            _record(
                QCCheckItem(
                    name="rec709_color",
                    passed=False,
                    severity="fail",
                    message=(
                        f"Invalid Rec.709 tags: space={c_space}, primaries={c_prim}, "
                        f"transfer={c_trc}, pix_fmt={pix_fmt}"
                    ),
                )
            )

        # 4. Duration consistency & A/V drift
        dur_tol = max(0.8, timeline.total_duration * 0.08)
        dur_diff = abs(actual_dur - timeline.total_duration)
        av_drift = abs(v_dur - a_dur)
        if actual_dur >= 0.3 and dur_diff <= dur_tol and av_drift <= 0.6:
            _record(
                QCCheckItem(
                    name="duration_and_av_sync",
                    passed=True,
                    severity="pass",
                    message=(
                        f"Duration {actual_dur:.2f}s matches expected {timeline.total_duration:.2f}s "
                        f"(A/V drift {av_drift:.3f}s)."
                    ),
                )
            )
        else:
            _record(
                QCCheckItem(
                    name="duration_and_av_sync",
                    passed=False,
                    severity="fail",
                    message=(
                        f"Duration/sync check failed: actual={actual_dur:.2f}s vs expected="
                        f"{timeline.total_duration:.2f}s, A/V drift={av_drift:.3f}s"
                    ),
                )
            )

        # 5. FFmpeg signal inspection (EBU R128, blackdetect, silencedetect)
        signals = analyze_ffmpeg_qc_signals(final_video_path)
        lufs = signals["integrated_lufs"]
        tp = signals["true_peak_dbfs"]
        black_list = signals["black_intervals"]
        silence_list = signals["silence_intervals"]

        has_non_muted_audio = any(
            s.audio_treatment != "mute" and s.has_source_audio for s in timeline.segments
        )

        # Loudness gate
        if tp is not None and tp > 1.0:
            _record(
                QCCheckItem(
                    name="audio_loudness",
                    passed=False,
                    severity="fail",
                    message=f"Audio true peak clipping detected ({tp:.1f} dBFS > +1.0 dBFS).",
                )
            )
        elif has_non_muted_audio and lufs is not None and lufs <= -55.0:
            _record(
                QCCheckItem(
                    name="audio_loudness",
                    passed=False,
                    severity="fail",
                    message=f"Audio output unexpectedly silent ({lufs:.1f} LUFS) despite active tracks.",
                )
            )
        elif lufs is not None and (lufs < -26.0 or lufs > -8.0):
            _record(
                QCCheckItem(
                    name="audio_loudness",
                    passed=True,
                    severity="warning",
                    message=f"Audio loudness {lufs:.1f} LUFS (TP {tp:.1f} dBFS) outside -26..-8 LUFS advisory window.",
                )
            )
        else:
            _record(
                QCCheckItem(
                    name="audio_loudness",
                    passed=True,
                    severity="pass",
                    message=f"EBU R128 loudness OK: {lufs} LUFS, true peak {tp} dBFS.",
                )
            )

        # Unexpected black intervals (exclude closing fade-out window)
        tail_fade_start = max(
            0.0,
            actual_dur - max(1.2, float(timeline.ending_configuration.fade_out_seconds) + 0.6),
        )
        unexpected_black = [
            b
            for b in black_list
            if not (b["end"] >= tail_fade_start and b["duration"] <= max(2.5, timeline.ending_configuration.fade_out_seconds + 1.2))
        ]
        if not unexpected_black:
            _record(
                QCCheckItem(
                    name="black_frames",
                    passed=True,
                    severity="pass",
                    message="No unexpected prolonged black frame intervals.",
                )
            )
        else:
            _record(
                QCCheckItem(
                    name="black_frames",
                    passed=False,
                    severity="fail",
                    message=f"Unexpected prolonged black frames detected: {unexpected_black}",
                )
            )

        # Unexpected dead silence intervals (exclude tail fade and intentional muted segments)
        muted_windows = [
            (s.timeline_start, s.timeline_end)
            for s in timeline.segments
            if s.audio_treatment == "mute" or not s.has_source_audio
        ]

        def _is_expected_silence(interval: dict[str, float]) -> bool:
            s_t = interval["start"]
            e_t = actual_dur if interval["end"] < 0 else interval["end"]
            if s_t >= tail_fade_start:
                return True
            return any(s_t >= ms - 0.3 and e_t <= me + 0.3 for ms, me in muted_windows)

        unexpected_silence = [
            {
                "start": si["start"],
                "end": actual_dur if si["end"] < 0 else si["end"],
                "duration": round((actual_dur - si["start"]) if si["duration"] < 0 else si["duration"], 3),
            }
            for si in silence_list
            if not _is_expected_silence(si)
        ]
        # Only fail if prolonged unexpected silence (>= 2.5s) occurs when non-muted segments exist
        long_unexpected_silence = [s for s in unexpected_silence if s["duration"] >= 2.5]
        if not long_unexpected_silence or not has_non_muted_audio:
            _record(
                QCCheckItem(
                    name="silence_intervals",
                    passed=True,
                    severity="pass",
                    message="No unexpected prolonged dead-silence intervals.",
                )
            )
        else:
            _record(
                QCCheckItem(
                    name="silence_intervals",
                    passed=False,
                    severity="fail",
                    message=f"Unexpected prolonged dead silence detected: {long_unexpected_silence}",
                )
            )

        # 6. SRT caption validation
        if srt_path is not None:
            if not srt_path.exists():
                _record(
                    QCCheckItem(
                        name="subtitle_srt",
                        passed=False,
                        severity="fail",
                        message=f"Expected SRT caption file missing: {srt_path}",
                    )
                )
            else:
                cues = parse_srt_timecodes(srt_path.read_text(encoding="utf-8"))
                order_ok = all(
                    cues[i][0] <= cues[i + 1][0] and cues[i][1] > cues[i][0]
                    for i in range(len(cues) - 1)
                ) and (not cues or cues[-1][1] > cues[-1][0])
                bounds_ok = not cues or cues[-1][1] <= actual_dur + 0.6
                count_ok = len(cues) == len(timeline.subtitle_cues)
                if order_ok and bounds_ok and count_ok:
                    _record(
                        QCCheckItem(
                            name="subtitle_srt",
                            passed=True,
                            severity="pass",
                            message=f"SRT validated ({len(cues)} cues aligned within {actual_dur:.2f}s).",
                        )
                    )
                else:
                    _record(
                        QCCheckItem(
                            name="subtitle_srt",
                            passed=False,
                            severity="fail",
                            message=(
                                f"SRT mismatch: cues={len(cues)} expected={len(timeline.subtitle_cues)}, "
                                f"order_ok={order_ok}, bounds_ok={bounds_ok}"
                            ),
                        )
                    )

        # 7. Originals preservation check
        if manifest is not None:
            missing_originals = [
                c.organized_path
                for c in manifest.clips
                if not Path(c.organized_path).exists() or Path(c.organized_path).stat().st_size == 0
            ]
            if not missing_originals:
                _record(
                    QCCheckItem(
                        name="originals_intact",
                        passed=True,
                        severity="pass",
                        message=f"All {len(manifest.clips)} original clips intact in 02_ORIGINALS.",
                    )
                )
            else:
                _record(
                    QCCheckItem(
                        name="originals_intact",
                        passed=False,
                        severity="fail",
                        message=f"Original footage missing from 02_ORIGINALS: {missing_originals}",
                    )
                )

        return QualityControlReport(
            day_id=timeline.day_id,
            passed=len(failures) == 0,
            final_video_path=final_video_path,
            preview_video_path=preview_video_path,
            srt_path=srt_path,
            thumbnail_path=thumbnail_path,
            actual_duration_seconds=round(actual_dur, 3),
            expected_duration_seconds=timeline.total_duration,
            actual_resolution=actual_res,
            actual_fps=actual_fps,
            integrated_lufs=lufs,
            true_peak_dbfs=tp,
            black_intervals=black_list,
            unexpected_black_intervals=unexpected_black,
            silence_intervals=silence_list,
            unexpected_silence_intervals=unexpected_silence,
            checks=checks,
            warnings=warnings,
            failures=failures,
            report_path=report_path,
        )

    @staticmethod
    def _write_report_atomic(output_path: Path, report: QualityControlReport) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(report.model_dump(mode="json"), indent=2, default=str), encoding="utf-8")
        os.replace(tmp, output_path)
