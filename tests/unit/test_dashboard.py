"""Tests for the FastAPI dashboard and API endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from revx.api.dashboard import create_app
from revx.constants import JobState


@pytest.fixture
def client(db, ssd_manager):
    """Create a FastAPI TestClient backed by test DB and simulated SSD."""
    submitted = []

    def on_note(day_id: str, note: str):
        submitted.append((day_id, note))

    app = create_app(db=db, ssd_manager=ssd_manager, on_note_submitted=on_note)
    app.state.submitted_notes = submitted
    return TestClient(app)


class TestDashboardRoutes:
    """Test dashboard pages and JSON APIs."""

    def test_health_endpoint(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["database"] == "ok"
        assert data["ssd_status"] == "connected"

    def test_dashboard_idle(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert "REVX" in resp.text
        assert "SIMULATED_SSD" in resp.text

    def test_dashboard_with_active_job_and_note_submission(self, client, db, ssd_manager):
        day_id = db.create_job()
        db.update_job_state(day_id, JobState.WAITING_FOR_DAILY_NOTE)
        db.register_incoming_file(
            day_id=day_id,
            filename="DJI_0001.MP4",
            filepath="/fake/DJI_0001.MP4",
            size_bytes=1024 * 1024,
        )

        # Page renders note form
        resp = client.get("/")
        assert resp.status_code == 200
        assert "DAY_001" in resp.text
        assert "DJI_0001.MP4" in resp.text
        assert "Submit Daily Brief" in resp.text

        # Submit text + voice note
        resp = client.post(
            "/submit-note",
            data={"creative_note": "Rode across Spiti pass, river crossing was the highlight."},
            files={"voice_note": ("note.webm", b"fake-audio-bytes", "audio/webm")},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        job = db.get_job(day_id)
        assert "Spiti pass" in job["creative_note"]
        assert job["voice_note_path"] is not None
        assert Path(job["voice_note_path"]).exists()
        assert client.app.state.submitted_notes == [
            (day_id, "Rode across Spiti pass, river crossing was the highlight.")
        ]

    def test_api_status_and_jobs(self, client, db):
        day_id = db.create_job()
        resp = client.get("/api/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ssd"]["status"] == "connected"
        assert data["active_job"]["day_id"] == day_id

        jobs_resp = client.get("/api/jobs")
        assert jobs_resp.status_code == 200
        assert len(jobs_resp.json()["jobs"]) == 1

        detail_resp = client.get(f"/api/job/{day_id}")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["job"]["day_id"] == day_id

    def test_api_job_not_found(self, client):
        resp = client.get("/api/job/DAY_999")
        assert resp.status_code == 404

    def test_api_setup_ssd_rejects_internal_path(self, client):
        resp = client.post(
            "/api/setup-ssd",
            data={"volume_path": str(Path.home())},
        )
        assert resp.status_code == 400
        assert resp.json()["status"] == "error"
