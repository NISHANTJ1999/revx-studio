"""Milestone 4 integration test: M1 -> M2 -> M3 -> M4 autonomous planning flow."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import pytest

from revx.agent.claude_editor import ClaudeEditor, ClaudeUsageLimitError
from revx.agent.memory import EditorialMemoryManager
from revx.constants import JobState
from revx.media.transcriber import Transcriber
from revx.models import EditPlan, IncomingFile, TranscriptSegment
from revx.service import StudioService
from tests.fixtures.generate_media import generate_test_clip


class _RideWhisperStub:
    def transcribe_wav(self, wav_path: Path, clip_id: str) -> tuple[Optional[str], list[TranscriptSegment]]:
        if clip_id.endswith("CLIP_002"):
            return "en", [
                TranscriptSegment(
                    segment_id=f"{clip_id}_T001",
                    clip_id=clip_id,
                    start_time=0.2,
                    end_time=1.3,
                    text="Crossing the mountain ridge right now!",
                    language="en",
                    confidence=0.94,
                )
            ]
        return "en", []


@pytest.mark.integration
class TestMilestone4AutonomousPlanning:
    """End-to-end flow from incoming footage to validated DAY_001_EDIT_PLAN.json."""

    def test_full_m1_to_m4_pipeline_and_resume_after_usage_limit(self, db, ssd_manager, tmp_path):
        base_time = datetime(2026, 11, 26, 7, 30, 0)
        incoming = ssd_manager.incoming_dir

        c1 = generate_test_clip(
            incoming / "DJI_20261126073000_0001_D.MP4",
            duration=1.5,
            resolution="320x240",
            creation_time=base_time,
            color="blue",
        )
        c2 = generate_test_clip(
            incoming / "DJI_20261126093000_0002_D.MP4",
            duration=1.5,
            resolution="320x240",
            creation_time=base_time + timedelta(hours=2),
            color="green",
        )
        c3 = generate_test_clip(
            incoming / "DJI_20261126113000_0003_D.MP4",
            duration=1.5,
            resolution="320x240",
            creation_time=base_time + timedelta(hours=4),
            color="red",
        )

        attempt_state = {"calls": 0, "prompts": []}

        def claude_runner(cmd):
            attempt_state["calls"] += 1
            prompt_text = cmd[cmd.index("-p") + 1]
            attempt_state["prompts"].append(prompt_text)

            # First attempt simulates temporary subscription quota limit
            if attempt_state["calls"] == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({
                        "type": "result",
                        "is_error": True,
                        "api_error_status": 429,
                        "result": "Subscription usage limit reached",
                    }),
                    stderr="",
                )

            # Second attempt succeeds with chronological plan
            plan = {
                "day_id": "DAY_001",
                "story_summary": "Dawn start through valley, crossing the mountain ridge, sunset return.",
                "main_highlight": "Crossing the mountain ridge",
                "opening_hook_style": "quiet_dawn_cold_start",
                "target_duration": 3.6,
                "timeline_fps": 30.0,
                "resolution": "3840x2160",
                "source_manifest_version": 1,
                "segment_sequence": [
                    {
                        "source_clip_id": "DAY_001_CLIP_001",
                        "source_order": 1,
                        "start_time": 0.0,
                        "end_time": 1.2,
                        "storytelling_role": "opening",
                        "transition_type": "cut",
                        "playback_speed": 1.0,
                        "audio_treatment": "keep_engine",
                    },
                    {
                        "source_clip_id": "DAY_001_CLIP_002",
                        "source_order": 2,
                        "start_time": 0.1,
                        "end_time": 1.4,
                        "storytelling_role": "highlight",
                        "transition_type": "crossfade",
                        "playback_speed": 1.0,
                        "audio_treatment": "keep_dialogue",
                    },
                    {
                        "source_clip_id": "DAY_001_CLIP_003",
                        "source_order": 3,
                        "start_time": 0.2,
                        "end_time": 1.3,
                        "storytelling_role": "closing",
                        "transition_type": "dip_to_black",
                        "playback_speed": 1.0,
                        "audio_treatment": "keep_engine",
                    },
                ],
                "music_selection": {"enabled": False, "style_notes": "Natural sound", "cues": []},
                "subtitle_configuration": {"enabled": True, "burn_in_dialogue": True, "languages": ["en"], "font_size": 38},
                "color_configuration": {"apply_dlog_m_lut": True, "exposure_bias": 0.0, "contrast": 1.03, "saturation": 1.04, "shadow_lift": 0.0, "highlight_rolloff": 0.0},
                "title_configuration": {"opening_title": "Mountain Ridge", "show_day_badge": True, "display_seconds": 3.0},
                "ending_configuration": {"closing_caption": "End of Day 1", "fade_out_seconds": 1.5},
            }
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"type": "result", "is_error": False, "structured_output": plan}),
                stderr="",
            )

        mem_mgr = EditorialMemoryManager(tmp_path / "memory.json")
        editor = ClaudeEditor(
            db=db,
            workspace_dir=ssd_manager.workspace_dir,
            assets_dir=ssd_manager.assets_dir,
            memory_manager=mem_mgr,
            cli_runner=claude_runner,
            claude_bin="/usr/local/bin/claude",
        )
        service = StudioService(
            db=db,
            ssd_manager=ssd_manager,
            auto_analyze=True,
            transcriber=Transcriber(backend=_RideWhisperStub()),
            generate_proxies=False,
            auto_plan=True,
            auto_render=False,
            claude_editor=editor,
        )

        for p in (c1, c2, c3):
            assert service.handle_incoming_file(
                IncomingFile(filename=p.name, filepath=p, size_bytes=p.stat().st_size, is_stable=True)
            ) == "DAY_001"

        # Brief triggers M2 ingestion -> M3 analysis -> M4 Claude (hits 429 quota limit)
        with pytest.raises(ClaudeUsageLimitError):
            service.submit_daily_note(
                "DAY_001",
                "Started early and crossed the mountain ridge at midday.",
                run_async=False,
                auto_ingest=True,
            )

        paused_job = db.get_job("DAY_001")
        assert paused_job["state"] == JobState.WAITING_FOR_CLAUDE_USAGE
        # Verify M3 analysis artifacts were preserved
        meta = db.get_job_metadata("DAY_001")
        assert Path(meta["analysis_summary_path"]).exists()

        # Resume only planning (does NOT re-run M2/M3)
        plan = service.run_planning("DAY_001")
        assert isinstance(plan, EditPlan)
        assert db.get_job("DAY_001")["state"] == JobState.PLAN_READY
        assert editor.get_edit_plan_path("DAY_001").exists()

        # Verify prompt included contact sheet path and daily note
        assert "contact_sheet_001.jpg" in attempt_state["prompts"][1]
        assert "mountain ridge" in attempt_state["prompts"][1].lower()

        # Verify chronological ordering in generated EditPlan
        orders = [s.source_order for s in plan.segment_sequence]
        assert orders == sorted(orders)

        # Verify editorial memory recorded hook
        assert mem_mgr.load().previous_hooks[0]["day_id"] == "DAY_001"
