"""Unit tests for Milestone 4: configs, editorial memory, EditPlan validation, and ClaudeEditor CLI."""

from __future__ import annotations

import json
import subprocess

import pytest
from pydantic import ValidationError

from revx.agent.claude_editor import (
    ClaudeAuthError,
    ClaudeEditor,
    ClaudePlanError,
    ClaudeUsageLimitError,
    validate_edit_plan_against_manifest,
)
from revx.agent.memory import EditorialMemoryManager
from revx.config.loader import load_all_editorial_configs
from revx.constants import JobState
from revx.models import (
    AnalysisSummary,
    ClipQualityReport,
    EditPlan,
    MediaCatalog,
    MediaCatalogClip,
    SourceClip,
    SourceManifest,
)


def _seed_day_artifacts(db, ssd_manager, day_id: str = "DAY_001") -> list[SourceClip]:
    """Create minimal valid M2 + M3 files in test workspace for ClaudeEditor unit tests."""
    db.create_job()
    db.set_creative_note(day_id, "Morning climb to Tamhini Ghat, waterfall highlight.")
    ws = ssd_manager.workspace_dir
    orig = ssd_manager.originals_dir / day_id
    orig.mkdir(parents=True, exist_ok=True)
    frames_dir = ws / "FRAMES" / day_id
    frames_dir.mkdir(parents=True, exist_ok=True)
    analysis_dir = ws / "ANALYSIS" / day_id
    analysis_dir.mkdir(parents=True, exist_ok=True)
    tr_dir = ws / "TRANSCRIPTS" / day_id
    tr_dir.mkdir(parents=True, exist_ok=True)

    sheet = frames_dir / "contact_sheet_001.jpg"
    sheet.write_bytes(b"fakejpeg")

    c1 = SourceClip(
        clip_id=f"{day_id}_CLIP_001",
        day_id=day_id,
        source_order=1,
        original_filename="DJI_0001.MP4",
        original_path=ssd_manager.incoming_dir / "DJI_0001.MP4",
        organized_path=orig / f"{day_id}_CLIP_001.MP4",
        sha256="h1",
        duration_seconds=20.0,
        resolution="3840x2160",
        fps=30.0,
        codec="hevc",
        color_profile="d_log_m",
        bit_depth=10,
    )
    c2 = SourceClip(
        clip_id=f"{day_id}_CLIP_002",
        day_id=day_id,
        source_order=2,
        original_filename="DJI_0002.MP4",
        original_path=ssd_manager.incoming_dir / "DJI_0002.MP4",
        organized_path=orig / f"{day_id}_CLIP_002.MP4",
        sha256="h2",
        duration_seconds=25.0,
        resolution="3840x2160",
        fps=60.0,
        codec="hevc",
        color_profile="d_log_m",
        bit_depth=10,
    )

    manifest = SourceManifest(day_id=day_id, source_count=2, total_duration_seconds=45.0, clips=[c1, c2])
    manifest_path = ws / "ANALYSIS" / f"{day_id}_source_manifest.json"
    manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    q1 = ClipQualityReport(
        clip_id=c1.clip_id, sampled_frame_count=2, avg_sharpness=120.0, min_sharpness=100.0,
        avg_brightness=125.0, overexposed_fraction=0.0, underexposed_fraction=0.0,
        exposure_status="balanced", blur_status="sharp", usable_score=0.9,
    )
    q2 = q1.model_copy(update={"clip_id": c2.clip_id})
    catalog = MediaCatalog(
        day_id=day_id,
        clip_count=2,
        total_duration_seconds=45.0,
        clips=[
            MediaCatalogClip(
                clip_id=c1.clip_id, source_order=1, original_filename="DJI_0001.MP4",
                duration_seconds=20.0, resolution="3840x2160", fps=30.0, codec="hevc",
                color_profile="d_log_m", bit_depth=10, scene_count=1, frame_count=1,
                has_speech=False, quality=q1,
            ),
            MediaCatalogClip(
                clip_id=c2.clip_id, source_order=2, original_filename="DJI_0002.MP4",
                duration_seconds=25.0, resolution="3840x2160", fps=60.0, codec="hevc",
                color_profile="d_log_m", bit_depth=10, scene_count=1, frame_count=1,
                has_speech=True, detected_language="en", quality=q2,
            ),
        ],
    )
    catalog_path = analysis_dir / "media_catalog.json"
    catalog_path.write_text(catalog.model_dump_json(indent=2), encoding="utf-8")

    scene_path = analysis_dir / "scene_index.json"
    scene_path.write_text("{}", encoding="utf-8")
    tr_path = tr_dir / "transcript.json"
    tr_path.write_text("{}", encoding="utf-8")
    srt_path = tr_dir / "transcript.srt"
    srt_path.write_text("", encoding="utf-8")

    summary = AnalysisSummary(
        day_id=day_id,
        clip_count=2,
        scene_count=2,
        frame_count=2,
        contact_sheets=[str(sheet)],
        speech_segment_count=1,
        detected_languages=["en"],
        media_catalog_path=str(catalog_path),
        scene_index_path=str(scene_path),
        transcript_path=str(tr_path),
        transcript_srt_path=str(srt_path),
    )
    summary_path = analysis_dir / "analysis_summary.json"
    summary_path.write_text(summary.model_dump_json(indent=2), encoding="utf-8")

    db.update_job_metadata(
        day_id,
        {
            "manifest_path": str(manifest_path),
            "analysis_summary_path": str(summary_path),
        },
    )
    db.update_job_state(day_id, JobState.ANALYZED)
    return [c1, c2]


def _valid_plan_dict(day_id: str = "DAY_001") -> dict:
    return {
        "day_id": day_id,
        "story_summary": "Early ride up Tamhini Ghat ending at the misty waterfall.",
        "main_highlight": "Waterfall crossing at Tamhini crest",
        "opening_hook_style": "engine_cold_start_road",
        "target_duration": 22.0,
        "timeline_fps": 30.0,
        "resolution": "3840x2160",
        "source_manifest_version": 1,
        "segment_sequence": [
            {
                "source_clip_id": f"{day_id}_CLIP_001",
                "source_order": 1,
                "start_time": 2.0,
                "end_time": 12.0,
                "storytelling_role": "opening",
                "transition_type": "cut",
                "playback_speed": 1.0,
                "audio_treatment": "keep_engine",
            },
            {
                "source_clip_id": f"{day_id}_CLIP_002",
                "source_order": 2,
                "start_time": 4.0,
                "end_time": 16.0,
                "storytelling_role": "highlight",
                "transition_type": "crossfade",
                "playback_speed": 0.5,
                "audio_treatment": "keep_dialogue",
            },
        ],
        "music_selection": {"enabled": False, "style_notes": "Natural exhaust & water", "cues": []},
        "subtitle_configuration": {"enabled": True, "burn_in_dialogue": True, "languages": ["en"], "font_size": 38},
        "color_configuration": {"apply_dlog_m_lut": True, "exposure_bias": 0.0, "contrast": 1.04, "saturation": 1.05, "shadow_lift": 0.0, "highlight_rolloff": 0.0},
        "title_configuration": {"opening_title": "Tamhini Mist", "show_day_badge": True, "display_seconds": 3.5},
        "ending_configuration": {"closing_caption": "Miles ahead", "fade_out_seconds": 1.5},
    }


class TestPermanentConfigsAndMemory:
    """Verify permanent editorial YAML configs and summarized memory."""

    def test_load_all_editorial_configs(self):
        configs = load_all_editorial_configs()
        assert configs["channel_identity"]["channel_name"] == "REVX NOMAD"
        assert configs["camera_profile"]["camera_model"] == "DJI Osmo Action 4"
        assert configs["editing_rules"]["chronological_order_required"] is True
        assert configs["audio_rules"]["preserve_natural_engine_audio"] is True
        assert configs["color_profile"]["output_color_space"] == "rec709"
        assert configs["export_profile"]["resolution"] == "3840x2160"

    def test_editorial_memory_persistence_and_rolling_hooks(self, tmp_path):
        mgr = EditorialMemoryManager(tmp_path / "memory.json")
        plan = EditPlan.model_validate(_valid_plan_dict("DAY_001"))
        mgr.record_plan(plan)
        mgr.add_user_correction("Keep music quieter when helmet mic speaks.")

        loaded = mgr.load()
        assert loaded.days_planned == 1
        assert loaded.previous_hooks[0]["day_id"] == "DAY_001"
        assert "Keep music quieter when helmet mic speaks." in loaded.user_corrections


class TestEditPlanValidationAndSafety:
    """Verify strict Pydantic and manifest safety guards."""

    def test_rejects_path_traversal_and_shell_injection(self):
        bad = _valid_plan_dict()
        bad["segment_sequence"][0]["source_clip_id"] = "../etc/passwd"
        with pytest.raises(ValidationError, match="Unsafe characters"):
            EditPlan.model_validate(bad)

        bad_title = _valid_plan_dict()
        bad_title["title_configuration"]["opening_title"] = "Ride; rm -rf /"
        with pytest.raises(ValidationError, match="Unsafe characters"):
            EditPlan.model_validate(bad_title)

    def test_rejects_chronological_and_manifest_violations(self, db, ssd_manager):
        clips = _seed_day_artifacts(db, ssd_manager)

        # Out-of-order segment_sequence
        reversed_plan = _valid_plan_dict()
        reversed_plan["segment_sequence"].reverse()
        plan = EditPlan.model_validate(reversed_plan)
        errs = validate_edit_plan_against_manifest(plan, clips, set(), "DAY_001")
        assert any("chronological violation" in e for e in errs)

        # Unknown clip ID + unapproved music track
        bad_assets = _valid_plan_dict()
        bad_assets["segment_sequence"][1]["source_clip_id"] = "DAY_001_CLIP_999"
        bad_assets["music_selection"] = {
            "enabled": True,
            "style_notes": "Acoustic",
            "cues": [
                {
                    "track_filename": "pirated_song.mp3",
                    "style_tag": "acoustic",
                    "start_timeline_seconds": 0.0,
                    "end_timeline_seconds": 10.0,
                }
            ],
        }
        plan2 = EditPlan.model_validate(bad_assets)
        errs2 = validate_edit_plan_against_manifest(plan2, clips, set(), "DAY_001")
        assert any("unknown source_clip_id" in e for e in errs2)
        assert any("Unapproved or missing local music track" in e for e in errs2)


class TestClaudeEditorCLIIntegration:
    """Verify official CLI command construction, auth/usage handling, repair limit, and caching."""

    def test_cli_flags_use_official_session_and_save_plan_idempotently(self, db, ssd_manager, tmp_path):
        _seed_day_artifacts(db, ssd_manager)
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd):
            seen_cmds.append(cmd)
            envelope = {
                "type": "result",
                "is_error": False,
                "structured_output": _valid_plan_dict("DAY_001"),
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope), stderr="")

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            assets_dir=ssd_manager.assets_dir,
            memory_manager=EditorialMemoryManager(tmp_path / "mem.json"),
            cli_runner=fake_runner,
            claude_bin="/usr/local/bin/claude",
        )
        plan = editor.create_edit_plan("DAY_001")
        assert plan.day_id == "DAY_001"
        assert db.get_job("DAY_001")["state"] == JobState.PLAN_READY
        assert editor.get_edit_plan_path("DAY_001").exists()

        # Verify official CLI flags and absence of --bare
        cmd = seen_cmds[0]
        assert cmd[0] == "/usr/local/bin/claude"
        assert "-p" in cmd
        assert "--output-format" in cmd and "json" in cmd
        assert "--json-schema" in cmd
        assert "--bare" not in cmd
        assert "--tools" in cmd and "Read" in cmd

        # Second call reuses persisted validated plan without invoking Claude again
        plan2 = editor.create_edit_plan("DAY_001")
        assert plan2.day_id == "DAY_001"
        assert len(seen_cmds) == 1

    def test_auth_failure_transitions_to_failed_claude(self, db, ssd_manager, tmp_path):
        _seed_day_artifacts(db, ssd_manager)

        def auth_fail_runner(cmd):
            envelope = {
                "type": "result",
                "is_error": True,
                "api_error_status": 401,
                "result": "Not logged in · Please run /login",
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope), stderr="")

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            memory_manager=EditorialMemoryManager(tmp_path / "mem.json"),
            cli_runner=auth_fail_runner,
            claude_bin="/usr/local/bin/claude",
        )
        with pytest.raises(ClaudeAuthError):
            editor.create_edit_plan("DAY_001")
        assert db.get_job("DAY_001")["state"] == JobState.FAILED_CLAUDE

    def test_usage_limit_pauses_at_waiting_for_claude_usage(self, db, ssd_manager, tmp_path):
        _seed_day_artifacts(db, ssd_manager)

        def quota_runner(cmd):
            envelope = {
                "type": "result",
                "is_error": True,
                "api_error_status": 429,
                "result": "Usage limit exceeded; try again later.",
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope), stderr="")

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            memory_manager=EditorialMemoryManager(tmp_path / "mem.json"),
            cli_runner=quota_runner,
            claude_bin="/usr/local/bin/claude",
        )
        with pytest.raises(ClaudeUsageLimitError):
            editor.create_edit_plan("DAY_001")
        assert db.get_job("DAY_001")["state"] == JobState.WAITING_FOR_CLAUDE_USAGE
        assert db.get_job_metadata("DAY_001")["analysis_summary_path"]  # M3 preserved

    def test_invalid_json_uses_at_most_one_repair_request(self, db, ssd_manager, tmp_path):
        _seed_day_artifacts(db, ssd_manager)
        calls = {"count": 0}

        def repair_then_succeed(cmd):
            calls["count"] += 1
            if calls["count"] == 1:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"type": "result", "result": "not valid json"}), stderr=""
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"type": "result", "structured_output": _valid_plan_dict("DAY_001")}),
                stderr="",
            )

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            memory_manager=EditorialMemoryManager(tmp_path / "mem.json"),
            cli_runner=repair_then_succeed,
            claude_bin="/usr/local/bin/claude",
        )
        plan = editor.create_edit_plan("DAY_001")
        assert calls["count"] == 2
        assert plan.day_id == "DAY_001"

    def test_two_consecutive_invalid_plans_abort_and_report(self, db, ssd_manager, tmp_path):
        _seed_day_artifacts(db, ssd_manager)
        calls = {"count": 0}

        def always_out_of_order(cmd):
            calls["count"] += 1
            bad = _valid_plan_dict("DAY_001")
            bad["segment_sequence"].reverse()  # Chronological violation
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"type": "result", "structured_output": bad}), stderr=""
            )

        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            memory_manager=EditorialMemoryManager(tmp_path / "mem.json"),
            cli_runner=always_out_of_order,
            claude_bin="/usr/local/bin/claude",
        )
        with pytest.raises(ClaudePlanError, match="after 1 repair retry"):
            editor.create_edit_plan("DAY_001")
        assert calls["count"] == 2  # Never exceeds 1 initial + 1 repair
        assert db.get_job("DAY_001")["state"] == JobState.FAILED_CLAUDE
        assert not editor.get_edit_plan_path("DAY_001").exists()
