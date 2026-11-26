"""Milestone 7 unit tests: QualityControlValidator checks, macOS notifications, and launchd."""

from __future__ import annotations

import plistlib
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from revx.api.dashboard import create_app
from revx.editor.subtitle_renderer import write_final_srt
from revx.editor.timeline_builder import (
    ExecutionTimeline,
    ResolvedSegment,
    ResolvedSubtitleCue,
)
from revx.launchd import (
    LAUNCHD_LABEL,
    install_launch_agent,
    render_launchd_plist,
    uninstall_launch_agent,
)
from revx.models import (
    ColorConfiguration,
    EndingConfiguration,
    SourceClip,
    SourceManifest,
    SubtitleConfiguration,
    TitleConfiguration,
)
from revx.notifications import (
    clear_discord_webhook_url,
    load_discord_webhook_url,
    mask_discord_webhook_url,
    notify,
    notify_claude_usage_paused,
    notify_job_complete,
    notify_job_failed,
    notify_qc_failed,
    notify_ssd_disconnected,
    save_discord_webhook_url,
    send_discord_notification,
    validate_discord_webhook_url,
)
from revx.quality_control import (
    QualityControlValidator,
    parse_qc_stderr,
    parse_srt_timecodes,
)


def _gen_qc_sample(
    path: Path,
    *,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    duration: float = 3.0,
    black_video: bool = False,
    silent_audio: bool = False,
    tail_fade: bool = False,
) -> Path:
    v_src = f"color=c=black:s={width}x{height}:r={fps}" if black_video else f"testsrc2=size={width}x{height}:rate={fps}"
    a_src = "anullsrc=channel_layout=stereo:sample_rate=48000" if silent_audio else "sine=frequency=440:sample_rate=48000"

    vf = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv,format=yuv420p"
    af = "anull"
    if tail_fade:
        fade_st = max(0.0, duration - 1.6)
        vf = f"{vf},fade=t=out:st={fade_st:.2f}:d=1.6"
        af = f"afade=t=out:st={fade_st:.2f}:d=1.6"

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            v_src,
            "-f",
            "lavfi",
            "-i",
            a_src,
            "-t",
            f"{duration:.2f}",
            "-vf",
            vf,
            "-af",
            af,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _timeline_fixture(tmp_path: Path, src_clip: Path, dur: float = 3.0, res: str = "1920x1080", fade_out: float = 0.0) -> ExecutionTimeline:
    return ExecutionTimeline(
        day_id="DAY_001",
        story_summary="Test ride summary",
        main_highlight="Mountain corner",
        target_resolution=res,
        target_fps=30.0,
        total_duration=dur,
        segments=[
            ResolvedSegment(
                segment_index=1,
                source_clip_id="DAY_001_CLIP_001",
                source_order=1,
                source_path=src_clip,
                source_in=0.0,
                source_out=dur,
                playback_speed=1.0,
                source_fps=30.0,
                has_source_audio=True,
                color_profile="rec709",
                apply_dlog_m_lut=False,
                transition_type="cut",
                transition_duration=0.0,
                audio_treatment="keep_dialogue",
                storytelling_role="opening",
                output_duration=dur,
                timeline_start=0.0,
                timeline_end=dur,
            )
        ],
        subtitle_cues=[
            ResolvedSubtitleCue(
                cue_index=1,
                start_time=0.2,
                end_time=1.4,
                text="Clear road ahead.",
                language="en",
                clip_id="DAY_001_CLIP_001",
            )
        ],
        color_configuration=ColorConfiguration(),
        subtitle_configuration=SubtitleConfiguration(enabled=True, burn_in_dialogue=True),
        title_configuration=TitleConfiguration(opening_title="Day 1"),
        ending_configuration=EndingConfiguration(closing_caption="End", fade_out_seconds=fade_out),
    )


class TestMilestone7QCValidator:
    """Technical quality control checks for resolution, black frames, silence, SRT & originals."""

    def test_parse_qc_stderr_and_srt_timecodes(self):
        sample_stderr = (
            "[blackdetect @ 0x1] black_start:1.0 black_end:2.8 black_duration:1.8\n"
            "[silencedetect @ 0x2] silence_start: 0.5\n"
            "[silencedetect @ 0x2] silence_end: 3.2 | silence_duration: 2.7\n"
            "  Integrated loudness:\n"
            "    I:         -14.2 LUFS\n"
            "  True peak:\n"
            "    Peak:      -1.1 dBFS\n"
        )
        parsed = parse_qc_stderr(sample_stderr)
        assert parsed["integrated_lufs"] == -14.2
        assert parsed["true_peak_dbfs"] == -1.1
        assert parsed["black_intervals"] == [{"start": 1.0, "end": 2.8, "duration": 1.8}]
        assert parsed["silence_intervals"] == [{"start": 0.5, "end": 3.2, "duration": 2.7}]

        cues = parse_srt_timecodes(
            "1\n00:00:00,200 --> 00:00:01,500\nFirst\n\n2\n00:00:02,000 --> 00:00:03,100\nSecond\n"
        )
        assert cues == [(0.2, 1.5), (2.0, 3.1)]

    def test_qc_catches_black_frames_silence_bad_srt_and_allows_closing_fade(self, db, ssd_manager, tmp_path):
        validator = QualityControlValidator(db=db, ssd_manager=ssd_manager)
        orig = tmp_path / "orig.mp4"
        orig.write_bytes(b"original-footage-bytes")
        manifest = SourceManifest(
            day_id="DAY_001",
            source_count=1,
            total_duration_seconds=3.0,
            clips=[
                SourceClip(
                    clip_id="DAY_001_CLIP_001",
                    day_id="DAY_001",
                    source_order=1,
                    original_filename="DJI_0001.MP4",
                    original_path=str(orig),
                    organized_path=str(orig),
                    file_size=orig.stat().st_size,
                    duration_seconds=3.0,
                    resolution="1920x1080",
                    fps=30.0,
                    codec="h264",
                    sha256="abc",
                )
            ],
        )

        # Good 1080p sample with valid tail fade-out (must NOT trigger false black/silence fail)
        good_vid = _gen_qc_sample(tmp_path / "good.mp4", duration=3.0, tail_fade=True)
        thumb = tmp_path / "thumb.jpg"
        Image.new("RGB", (640, 360), (20, 40, 60)).save(thumb, "JPEG")
        tl_good = _timeline_fixture(tmp_path, orig, dur=3.0, res="1920x1080", fade_out=1.5)
        srt_good = tmp_path / "good.srt"
        write_final_srt(tl_good, srt_good)

        ok_report = validator.evaluate_artifacts(
            timeline=tl_good,
            final_video_path=good_vid,
            preview_video_path=good_vid,
            srt_path=srt_good,
            thumbnail_path=thumb,
            manifest=manifest,
        )
        assert ok_report.passed is True
        assert ok_report.failures == []

        # Defective sample: unexpected prolonged black frames + dead silence + bad SRT
        bad_vid = _gen_qc_sample(
            tmp_path / "bad_black_silent.mp4",
            duration=3.2,
            black_video=True,
            silent_audio=True,
        )
        bad_srt = tmp_path / "bad.srt"
        bad_srt.write_text("1\n00:00:12,000 --> 00:00:15,000\nOut of bounds\n", encoding="utf-8")

        tl_bad = _timeline_fixture(tmp_path, orig, dur=3.2, res="1920x1080", fade_out=0.0)
        fail_report = validator.evaluate_artifacts(
            timeline=tl_bad,
            final_video_path=bad_vid,
            preview_video_path=bad_vid,
            srt_path=bad_srt,
            thumbnail_path=thumb,
            manifest=manifest,
        )
        assert fail_report.passed is False
        failed_names = {c.name for c in fail_report.checks if not c.passed}
        assert "black_frames" in failed_names
        assert "silence_intervals" in failed_names
        assert "audio_loudness" in failed_names
        assert "subtitle_srt" in failed_names


class TestMilestone7NotificationsAndLaunchd:
    """Verification for macOS notifications and launchd plist lifecycle."""

    def test_notifications_invocation_and_escaping(self, monkeypatch):
        captured: list[list[str]] = []

        def _fake_run(cmd):
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        assert notify('Title "Test"', 'Line 1\n"Quoted"', subtitle="Sub", runner=_fake_run) is True
        assert captured[0][0] == "osascript"
        script = captured[0][2]
        assert '\\"Quoted\\"' in script
        assert "\n" not in script

        # Verify convenience wrappers invoke subprocess.run cleanly
        calls: list[list[str]] = []
        real_run = subprocess.run

        def _spy(cmd, **kw):
            if cmd and cmd[0] == "osascript":
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, **kw)

        monkeypatch.setattr(subprocess, "run", _spy)
        assert notify_job_complete("DAY_001") is True
        assert notify_job_failed("DAY_001", "boom") is True
        assert notify_qc_failed("DAY_001", ["Clip silence"]) is True
        assert notify_claude_usage_paused("DAY_001") is True
        assert notify_ssd_disconnected() is True
        assert len(calls) == 5

        monkeypatch.setenv("REVX_DISABLE_NOTIFICATIONS", "1")
        assert notify_job_complete("DAY_002") is False

    def test_launchd_plist_render_install_and_uninstall(self, tmp_path: Path):
        agents_dir = tmp_path / "LaunchAgents"
        fake_repo = tmp_path / "repo"
        fake_python = tmp_path / "venv" / "bin" / "python3"
        fake_home = tmp_path / "home"

        xml_str = render_launchd_plist(
            repo_dir=fake_repo,
            python_bin=fake_python,
            home_dir=fake_home,
        )
        parsed = plistlib.loads(xml_str.encode("utf-8"))
        assert parsed["Label"] == LAUNCHD_LABEL
        assert parsed["ProgramArguments"][0] == str(fake_python.resolve())
        assert parsed["WorkingDirectory"] == str(fake_repo.resolve())
        assert "__HOME__" not in xml_str

        plist_file = install_launch_agent(
            repo_dir=fake_repo,
            python_bin=fake_python,
            home_dir=fake_home,
            launch_agents_dir=agents_dir,
            load_now=False,
        )
        assert plist_file.exists()
        assert plist_file.name == f"{LAUNCHD_LABEL}.plist"

        assert uninstall_launch_agent(launch_agents_dir=agents_dir, unload_now=False) is True
        assert not plist_file.exists()
        assert uninstall_launch_agent(launch_agents_dir=agents_dir, unload_now=False) is False

    def test_discord_webhook_validation_config_and_rich_embed_delivery(self, db, ssd_manager, tmp_path, monkeypatch):
        sample_url = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz"
        assert validate_discord_webhook_url(f"  {sample_url}  ") == sample_url
        with pytest.raises(ValueError):
            validate_discord_webhook_url("https://example.com/not-discord")

        masked = mask_discord_webhook_url(sample_url)
        assert "AbCd...WxYz" in masked
        assert "EfGhIjKlMnOpQrStUv" not in masked

        cfg_file = tmp_path / "cfg" / "discord_config.json"
        save_discord_webhook_url(sample_url, config_path=cfg_file)
        assert cfg_file.exists()
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
        assert load_discord_webhook_url(config_path=cfg_file) == sample_url

        sent_payloads: list[tuple[str, dict]] = []

        class _FakeResp:
            status_code = 204

        def _fake_post(url: str, *, json: dict, timeout: float):
            sent_payloads.append((url, json))
            return _FakeResp()

        assert (
            send_discord_notification(
                title="REVX Studio",
                message="DAY_001 ready",
                subtitle="Production Complete",
                fields={"Spec": "3840x2160 @ 30fps"},
                config_path=cfg_file,
                http_post=_fake_post,
            )
            is True
        )
        assert len(sent_payloads) == 1
        assert sent_payloads[0][0] == sample_url
        embed = sent_payloads[0][1]["embeds"][0]
        assert "Production Complete" in embed["title"]
        assert embed["fields"][0]["name"] == "Spec"

        # Network errors never crash callers
        def _broken_post(*args, **kwargs):
            raise RuntimeError("offline")

        assert (
            send_discord_notification(
                title="REVX",
                message="offline test",
                config_path=cfg_file,
                http_post=_broken_post,
            )
            is False
        )

        assert clear_discord_webhook_url(config_path=cfg_file) is True
        assert load_discord_webhook_url(config_path=cfg_file) is None

        # Dashboard API / HTML form never exposes raw token
        app = create_app(db=db, ssd_manager=ssd_manager)
        client = TestClient(app)

        bad_resp = client.post("/api/setup-discord", data={"webhook_url": "http://bad.local/hook", "action": "save"})
        assert bad_resp.status_code == 400

        ok_resp = client.post("/api/setup-discord", data={"webhook_url": sample_url, "action": "save"})
        assert ok_resp.status_code == 200
        assert ok_resp.json()["configured"] is True
        assert "EfGhIjKlMnOpQrStUv" not in ok_resp.text

        html = client.get("/").text
        assert "Discord Notifications" in html
        assert "AbCd...WxYz" in html
        assert sample_url not in html

        monkeypatch.setattr("revx.notifications.httpx.post", _fake_post)
        real_run = subprocess.run
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", "") if cmd and cmd[0] == "osascript" else real_run(cmd, **kw),
        )
        test_ping = client.post("/api/test-discord")
        assert test_ping.status_code == 200
        assert test_ping.json()["sent"] is True
        assert len(sent_payloads) == 2

        clear_resp = client.post("/api/setup-discord", data={"action": "clear"})
        assert clear_resp.status_code == 200
        assert clear_resp.json()["configured"] is False

        # Saving via HTML form auto-sends a welcome confirmation alert
        form_resp = client.post(
            "/discord/configure",
            data={"webhook_url": sample_url, "action": "save"},
            follow_redirects=False,
        )
        assert form_resp.status_code == 303
        assert len(sent_payloads) == 3
        assert "Webhook Connected" in sent_payloads[2][1]["embeds"][0]["title"]

