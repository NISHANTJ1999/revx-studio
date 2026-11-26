"""Shared pytest fixtures for REVX Studio tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from revx.constants import SSD_DIRS, SSD_ROOT_NAME
from revx.storage.database import RevxDatabase
from revx.storage.ssd_manager import SSDManager


@pytest.fixture
def tmp_dir(tmp_path):
    """Provide a temporary directory."""
    return tmp_path


@pytest.fixture
def db(tmp_path) -> RevxDatabase:
    """Create a test database in a temp directory."""
    db_path = tmp_path / "test.db"
    database = RevxDatabase(db_path=db_path)
    database.connect()
    yield database
    database.close()


@pytest.fixture
def ssd_dir(tmp_path) -> Path:
    """Create a simulated SSD directory structure."""
    ssd_root = tmp_path / "fake_ssd"
    ssd_root.mkdir()
    revx_root = ssd_root / SSD_ROOT_NAME
    revx_root.mkdir()
    for subdir in SSD_DIRS:
        (revx_root / subdir).mkdir(parents=True, exist_ok=True)
    return ssd_root


@pytest.fixture
def ssd_manager(tmp_path, ssd_dir) -> SSDManager:
    """Create an SSD manager with a simulated SSD."""
    # Monkey-patch the config file location for tests
    import revx.storage.ssd_manager as ssd_mod
    original_config = ssd_mod.SSD_CONFIG_FILE
    ssd_mod.SSD_CONFIG_FILE = tmp_path / "test_ssd_config.json"

    mgr = SSDManager()
    mgr.setup_ssd_simulated(ssd_dir)

    yield mgr

    ssd_mod.SSD_CONFIG_FILE = original_config


@pytest.fixture
def incoming_dir(ssd_dir) -> Path:
    """Return the 01_INCOMING directory."""
    return ssd_dir / SSD_ROOT_NAME / "01_INCOMING"


@pytest.fixture
def originals_dir(ssd_dir) -> Path:
    """Return the 02_ORIGINALS directory."""
    return ssd_dir / SSD_ROOT_NAME / "02_ORIGINALS"


@pytest.fixture(autouse=True)
def _isolate_discord_config(tmp_path, monkeypatch):
    """Prevent tests from reading or writing the user's real Discord webhook config."""
    import revx.notifications as notif_mod

    monkeypatch.setattr(notif_mod, "DISCORD_CONFIG_FILE", tmp_path / "discord_config.json")
    monkeypatch.delenv("REVX_DISCORD_WEBHOOK_URL", raising=False)
