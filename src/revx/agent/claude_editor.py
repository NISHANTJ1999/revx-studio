"""Claude Creative Intelligence module using the official Claude Code CLI.

Invokes the user's personally authenticated `claude` binary in non-interactive
print mode (`claude -p --output-format json --json-schema ...`) to inspect local
contact sheets, media catalog, transcripts, daily brief, channel identity, and
summarized editorial memory, returning a validated EditPlan JSON.

Never uploads raw video files, never executes FFmpeg, and never defaults to
API-key billing or custom OAuth token extraction.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Optional

from pydantic import ValidationError

from revx.agent.memory import EditorialMemoryManager
from revx.config.loader import load_all_editorial_configs
from revx.constants import SUPPORTED_AUDIO_ASSET_EXTENSIONS, JobState
from revx.models import (
    AnalysisSummary,
    EditorialMemory,
    EditPlan,
    MediaCatalog,
    SourceClip,
    SourceManifest,
)
from revx.storage.database import RevxDatabase

logger = logging.getLogger("revx.agent.claude_editor")


class ClaudeEditorError(Exception):
    """Base error for Claude CLI creative planning."""


class ClaudeAuthError(ClaudeEditorError):
    """Raised when Claude Code CLI is not logged in / fails authentication."""


class ClaudeUsageLimitError(ClaudeEditorError):
    """Raised when Claude subscription usage or rate limits are hit."""


class ClaudePlanError(ClaudeEditorError):
    """Raised when Claude returns invalid/non-chronological plan after repair."""


CLIRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def default_cli_runner(cmd: list[str], timeout_seconds: int = 300) -> subprocess.CompletedProcess[str]:
    """Execute the official unmodified claude executable safely (never shell=True)."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )


def validate_edit_plan_against_manifest(
    plan: EditPlan,
    source_clips: list[SourceClip],
    available_music_files: set[str],
    day_id: str,
) -> list[str]:
    """Independently validate an EditPlan against trusted local manifest and chronology.

    Returns:
        List of human-readable validation error strings (empty if valid).
    """
    errors: list[str] = []
    if plan.day_id != day_id:
        errors.append(f"day_id mismatch: expected {day_id}, got {plan.day_id}")

    clip_map = {c.clip_id: c for c in source_clips}
    if not plan.segment_sequence:
        errors.append("segment_sequence must contain at least one segment")
        return errors

    prev_order = -1
    prev_clip_id: Optional[str] = None
    prev_end_time = -1.0

    for idx, seg in enumerate(plan.segment_sequence, start=1):
        clip = clip_map.get(seg.source_clip_id)
        if clip is None:
            errors.append(f"Segment {idx}: unknown source_clip_id '{seg.source_clip_id}'")
            continue

        if seg.source_order != clip.source_order:
            errors.append(
                f"Segment {idx}: source_order {seg.source_order} does not match manifest order "
                f"{clip.source_order} for {seg.source_clip_id}"
            )

        if seg.source_order < prev_order:
            errors.append(
                f"Segment {idx}: chronological violation ({seg.source_order} < {prev_order})"
            )

        if seg.source_clip_id == prev_clip_id and seg.start_time < prev_end_time - 1e-6:
            errors.append(
                f"Segment {idx}: intra-clip timestamp violation on {seg.source_clip_id} "
                f"(start_time {seg.start_time} < previous end_time {prev_end_time})"
            )

        if seg.end_time > clip.duration_seconds + 0.05:
            errors.append(
                f"Segment {idx}: end_time {seg.end_time} exceeds clip duration "
                f"{clip.duration_seconds:.2f}s for {seg.source_clip_id}"
            )

        prev_order = seg.source_order
        prev_clip_id = seg.source_clip_id
        prev_end_time = seg.end_time

    # Opening must draw from earliest available chronological footage
    if source_clips:
        earliest_order = min(c.source_order for c in source_clips)
        first_seg = plan.segment_sequence[0]
        if first_seg.source_order > earliest_order + 1 and len(source_clips) > 2:
            errors.append(
                f"Opening segment uses source_order {first_seg.source_order}; "
                f"expected earliest chronological footage (order {earliest_order})"
            )

    # Music tracks must be locally licensed assets only
    if plan.music_selection.enabled:
        for cue in plan.music_selection.cues:
            if cue.track_filename not in available_music_files:
                errors.append(
                    f"Unapproved or missing local music track: '{cue.track_filename}'"
                )

    return errors


class ClaudeEditor:
    """Autonomous editorial director powered by the official Claude Code CLI."""

    def __init__(
        self,
        db: RevxDatabase,
        workspace_dir: Path,
        assets_dir: Optional[Path] = None,
        memory_manager: Optional[EditorialMemoryManager] = None,
        cli_runner: Optional[CLIRunner] = None,
        claude_bin: Optional[str] = None,
    ):
        self.db = db
        self.workspace_dir = workspace_dir
        self.assets_dir = assets_dir
        self.memory_manager = memory_manager or EditorialMemoryManager()
        self._cli_runner = cli_runner or default_cli_runner
        self._claude_bin = claude_bin

    def get_edit_plan_path(self, day_id: str) -> Path:
        return self.workspace_dir / "EDIT_PLANS" / f"{day_id}_EDIT_PLAN.json"

    def list_approved_music(self) -> set[str]:
        """List approved local music filenames in 05_ASSETS/MUSIC."""
        if not self.assets_dir:
            return set()
        music_dir = self.assets_dir / "MUSIC"
        if not music_dir.exists():
            return set()
        return {
            p.name
            for p in music_dir.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_ASSET_EXTENSIONS
        }

    def create_edit_plan(self, day_id: str) -> EditPlan:
        """Generate, validate, and save DAY_NNN_EDIT_PLAN.json (max 1 repair retry)."""
        plan_path = self.get_edit_plan_path(day_id)

        # Idempotency & usage control: reuse already-validated plan
        if plan_path.exists():
            try:
                existing = EditPlan.model_validate(
                    json.loads(plan_path.read_text(encoding="utf-8"))
                )
                source_clips = self._load_source_clips(day_id)
                errs = validate_edit_plan_against_manifest(
                    existing, source_clips, self.list_approved_music(), day_id
                )
                if not errs:
                    logger.info("Reusing existing validated edit plan for %s", day_id)
                    return existing
            except Exception:
                logger.warning("Existing edit plan for %s invalid; regenerating", day_id)

        job = self.db.get_job(day_id)
        if not job:
            raise ClaudePlanError(f"Job not found: {day_id}")

        source_clips = self._load_source_clips(day_id)
        if not source_clips:
            raise ClaudePlanError(f"No source clips available for {day_id}")

        summary, catalog = self._load_analysis_artifacts(day_id)
        configs = load_all_editorial_configs()
        memory = self.memory_manager.load()
        available_music = self.list_approved_music()

        claude_exe = self._resolve_claude_executable()
        system_prompt = self._build_system_prompt(configs, memory)
        base_prompt = self._build_user_prompt(
            day_id=day_id,
            creative_note=job.get("creative_note") or "",
            summary=summary,
            catalog=catalog,
            source_clips=source_clips,
            available_music=available_music,
            configs=configs,
        )

        self.db.update_job_state(day_id, JobState.CLAUDE_PLANNING)

        repair_feedback: Optional[str] = None
        last_error: str = ""

        # Maximum 1 initial attempt + 1 automated repair request (Section 9 & 18)
        for attempt in range(2):
            prompt = base_prompt
            if repair_feedback:
                prompt = (
                    f"{base_prompt}\n\n"
                    "PREVIOUS PLAN REJECTED BY VALIDATOR. FIX THESE EXACT ERRORS WITHOUT CHANGING CHRONOLOGY:\n"
                    f"{repair_feedback}"
                )

            try:
                raw_plan = self._invoke_claude_cli(
                    claude_exe=claude_exe,
                    prompt=prompt,
                    system_prompt=system_prompt,
                    day_id=day_id,
                )
            except ClaudeAuthError as exc:
                self.db.increment_retry(day_id)
                self.db.update_job_state(day_id, JobState.FAILED_CLAUDE, str(exc))
                raise
            except ClaudeUsageLimitError as exc:
                # Preserve all M1-M3 completed work cleanly when subscription quota pauses
                self.db.update_job_state(day_id, JobState.WAITING_FOR_CLAUDE_USAGE, str(exc))
                raise
            except ClaudePlanError as exc:
                last_error = str(exc)
                logger.warning(
                    "Claude CLI output error for %s (attempt %d/2): %s",
                    day_id,
                    attempt + 1,
                    last_error,
                )
                repair_feedback = last_error
                continue

            self.db.update_job_state(day_id, JobState.VALIDATING_EDIT_PLAN)
            try:
                plan = EditPlan.model_validate(raw_plan)
                errors = validate_edit_plan_against_manifest(
                    plan, source_clips, available_music, day_id
                )
                if not errors:
                    self._save_plan_atomic(plan_path, plan)
                    self.memory_manager.record_plan(plan)
                    self.db.update_job_metadata(
                        day_id,
                        {
                            "edit_plan_path": str(plan_path),
                            "edit_plan_story_summary": plan.story_summary,
                            "edit_plan_highlight": plan.main_highlight,
                        },
                    )
                    self.db.update_job_state(day_id, JobState.PLAN_READY)
                    logger.info("Validated and saved edit plan: %s", plan_path.name)
                    return plan
                last_error = "; ".join(errors)
            except (ValidationError, TypeError, ValueError) as exc:
                last_error = str(exc)

            logger.warning(
                "Claude plan validation failed for %s (attempt %d/2): %s",
                day_id,
                attempt + 1,
                last_error,
            )
            repair_feedback = last_error

        self.db.increment_retry(day_id)
        fail_msg = f"Edit plan validation failed after 1 repair retry: {last_error}"
        self.db.update_job_state(day_id, JobState.FAILED_CLAUDE, fail_msg)
        raise ClaudePlanError(fail_msg)

    def _resolve_claude_executable(self) -> str:
        exe = self._claude_bin or shutil.which("claude")
        if not exe:
            raise ClaudeAuthError(
                "Official 'claude' CLI executable not found on PATH. Install Claude Code CLI first."
            )
        return exe

    def _invoke_claude_cli(
        self,
        claude_exe: str,
        prompt: str,
        system_prompt: str,
        day_id: str,
    ) -> dict:
        """Execute official `claude -p` CLI and extract structured EditPlan JSON."""
        schema_str = json.dumps(EditPlan.model_json_schema(), separators=(",", ":"))
        frames_dir = self.workspace_dir / "FRAMES" / day_id
        analysis_dir = self.workspace_dir / "ANALYSIS" / day_id
        transcripts_dir = self.workspace_dir / "TRANSCRIPTS" / day_id

        cmd = [
            claude_exe,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--json-schema",
            schema_str,
            "--tools",
            "Read",
            "--allowedTools",
            "Read",
            "--disallowedTools",
            "Bash,Edit,Write,WebFetch,WebSearch",
            "--permission-mode",
            "dontAsk",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--system-prompt",
            system_prompt,
            "--add-dir",
            str(frames_dir),
            "--add-dir",
            str(analysis_dir),
            "--add-dir",
            str(transcripts_dir),
        ]

        try:
            proc = self._cli_runner(cmd)
        except subprocess.TimeoutExpired as exc:
            raise ClaudePlanError("Claude Code CLI timed out during edit planning") from exc
        except FileNotFoundError as exc:
            raise ClaudeAuthError("Claude Code CLI executable missing") from exc

        stdout_text = (proc.stdout or "").strip()
        stderr_text = (proc.stderr or "").strip()
        combined_lower = f"{stdout_text}\n{stderr_text}".lower()

        if not stdout_text:
            self._raise_classified_error(combined_lower, proc.returncode, stderr_text)

        try:
            envelope = json.loads(stdout_text)
        except json.JSONDecodeError as exc:
            self._raise_classified_error(combined_lower, proc.returncode, stdout_text)
            raise ClaudePlanError(f"Claude CLI returned non-JSON output: {exc}") from exc

        if not isinstance(envelope, dict):
            raise ClaudePlanError("Unexpected Claude CLI JSON output structure")

        if envelope.get("is_error") or proc.returncode != 0:
            err_detail = str(envelope.get("result") or stderr_text or stdout_text)
            api_status = envelope.get("api_error_status")
            self._raise_classified_error(
                err_detail.lower(),
                proc.returncode,
                err_detail,
                api_status=api_status,
            )

        # Official CLI returns structured output in `structured_output` (or JSON string in `result`)
        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            return structured

        result_field = envelope.get("result")
        if isinstance(result_field, dict):
            return result_field
        if isinstance(result_field, str):
            cleaned = result_field.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.strip("`").lstrip("json").strip()
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError as exc:
                raise ClaudePlanError(f"Claude CLI result field was not valid JSON: {exc}") from exc

        raise ClaudePlanError("Claude CLI output contained neither structured_output nor JSON result")

    @staticmethod
    def _raise_classified_error(
        lower_msg: str,
        returncode: int,
        raw_detail: str,
        api_status: Optional[int] = None,
    ) -> None:
        if api_status == 401 or any(
            tok in lower_msg
            for tok in ("not logged in", "please run /login", "unauthorized", "authentication", "oauth")
        ):
            raise ClaudeAuthError(
                f"Claude CLI authentication failed ({raw_detail[:200]}). Run 'claude auth login'."
            )
        if api_status == 429 or any(
            tok in lower_msg
            for tok in ("usage limit", "rate limit", "quota", "too many requests", "overloaded", "529")
        ):
            raise ClaudeUsageLimitError(
                f"Claude usage/rate limit reached ({raw_detail[:200]}). Job paused safely."
            )
        if returncode != 0:
            raise ClaudePlanError(f"Claude CLI exited with {returncode}: {raw_detail[:300]}")

    def _build_system_prompt(
        self, configs: dict[str, dict], memory: EditorialMemory
    ) -> str:
        channel = configs.get("channel_identity", {})
        editing = configs.get("editing_rules", {})
        audio = configs.get("audio_rules", {})
        color = configs.get("color_profile", {})
        export = configs.get("export_profile", {})

        return (
            f"You are the lead documentary film editor for '{channel.get('channel_name', 'REVX NOMAD')}' "
            f"({channel.get('tagline', 'Solo motorcycle adventures')}).\n"
            f"Style: {', '.join(channel.get('style', []))}.\n"
            f"Preferences: {', '.join(channel.get('preferences', []))}.\n"
            f"Avoid: {', '.join(channel.get('avoid', []))}.\n\n"
            "PERMANENT NON-NEGOTIABLE RULES:\n"
            "1. STRICT CHRONOLOGY: Preserve exact chronological recording order. "
            "segment_sequence MUST satisfy source_order[i] <= source_order[i+1], and for segments "
            "from the same clip, start_time must be >= previous end_time. Never create flashbacks or flash-forwards.\n"
            "2. OPENING & HIGHLIGHT: Open using earliest chronological footage. Give the main highlight "
            "strong creative emphasis AT ITS REAL CHRONOLOGICAL POSITION.\n"
            "3. NO FABRICATION: Never invent dialogue, locations, or events absent from footage/transcripts/note.\n"
            "4. NATURAL AUDIO FIRST: Dialogue > motorcycle engine & ambient > environmental > music. "
            "Only select music tracks explicitly listed as available local files; if none exist, set music_selection.enabled=false.\n"
            "5. STRUCTURED OUTPUT ONLY: Never output shell commands or file paths outside approved fields.\n\n"
            f"Editing Constraints: {json.dumps(editing)}\n"
            f"Audio Rules: {json.dumps(audio)}\n"
            f"Color Profile: {json.dumps(color)}\n"
            f"Export Profile: {json.dumps(export)}\n"
            f"Summarized Editorial Memory (avoid repeating recent hooks): {memory.model_dump_json()}"
        )

    def _build_user_prompt(
        self,
        day_id: str,
        creative_note: str,
        summary: AnalysisSummary,
        catalog: MediaCatalog,
        source_clips: list[SourceClip],
        available_music: set[str],
        configs: dict[str, dict],
    ) -> str:
        sheets_list = "\n".join(f"  - {p}" for p in summary.contact_sheets) or "  (none)"
        clip_lines = []
        for clip in catalog.clips:
            clip_lines.append(
                f"  - {clip.clip_id} | order={clip.source_order} | dur={clip.duration_seconds:.2f}s | "
                f"{clip.resolution}@{clip.fps:.1f}fps | color={clip.bit_depth}-bit {clip.color_profile} | "
                f"sharp={clip.quality.blur_status} ({clip.quality.usable_score}) | "
                f"speech={clip.has_speech} ({clip.detected_language or 'none'})"
            )

        music_text = (
            ", ".join(sorted(available_music))
            if available_music
            else "(none available — set music_selection.enabled=false)"
        )
        export_cfg = configs.get("export_profile", {})
        editing_cfg = configs.get("editing_rules", {})

        return (
            f"Create the chronological EditPlan JSON for {day_id}.\n\n"
            f"DAILY CREATIVE NOTE:\n{creative_note or '(No note provided)'}\n\n"
            f"CONTACT SHEETS (inspect these JPEGs using Read before selecting segments):\n{sheets_list}\n\n"
            f"SUPPORTING FILES (inspect if needed using Read):\n"
            f"  - Transcript JSON: {summary.transcript_path}\n"
            f"  - Scene Index JSON: {summary.scene_index_path}\n\n"
            f"CHRONOLOGICAL SOURCE CLIPS (source_manifest_version={catalog.source_manifest_version}):\n"
            + "\n".join(clip_lines)
            + f"\n\nAPPROVED LOCAL MUSIC FILES: {music_text}\n"
            f"TARGET RESOLUTION: {export_cfg.get('resolution', '3840x2160')} @ "
            f"{export_cfg.get('fps', 30.0)} FPS\n"
            f"DEFAULT TARGET DURATION: {editing_cfg.get('default_target_duration_seconds', 480)}s "
            "(scale proportionally if total raw footage is shorter).\n"
            "Return ONLY valid JSON matching the schema."
        )

    def _load_source_clips(self, day_id: str) -> list[SourceClip]:
        meta = self.db.get_job_metadata(day_id)
        manifest_path = meta.get("manifest_path")
        if manifest_path and Path(manifest_path).exists():
            data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            return SourceManifest.model_validate(data).clips
        return []

    def _load_analysis_artifacts(self, day_id: str) -> tuple[AnalysisSummary, MediaCatalog]:
        meta = self.db.get_job_metadata(day_id)
        summary_path = meta.get("analysis_summary_path")
        if not summary_path or not Path(summary_path).exists():
            raise ClaudePlanError(f"Milestone 3 analysis summary missing for {day_id}")
        summary = AnalysisSummary.model_validate(
            json.loads(Path(summary_path).read_text(encoding="utf-8"))
        )
        catalog = MediaCatalog.model_validate(
            json.loads(Path(summary.media_catalog_path).read_text(encoding="utf-8"))
        )
        return summary, catalog

    @staticmethod
    def _save_plan_atomic(plan_path: Path, plan: EditPlan) -> None:
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = plan_path.with_suffix(".json.tmp")
        tmp.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, plan_path)
