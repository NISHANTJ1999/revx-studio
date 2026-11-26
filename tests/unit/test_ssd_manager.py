"""Tests for the SSD manager module."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from revx.constants import SSD_DIRS, SSD_ROOT_NAME
from revx.models import SSDStatus
from revx.storage.ssd_manager import SSDManager


class TestSSDDirectoryCreation:
    """Test SSD directory structure creation."""

    def test_simulated_ssd_creates_all_directories(self, ssd_dir):
        """Verify all required directories are created on the simulated SSD."""
        revx_root = ssd_dir / SSD_ROOT_NAME
        assert revx_root.exists()
        for subdir in SSD_DIRS:
            assert (revx_root / subdir).exists(), f"Missing directory: {subdir}"

    def test_incoming_dir_exists(self, ssd_dir):
        assert (ssd_dir / SSD_ROOT_NAME / "01_INCOMING").exists()

    def test_originals_dir_exists(self, ssd_dir):
        assert (ssd_dir / SSD_ROOT_NAME / "02_ORIGINALS").exists()

    def test_workspace_dirs_exist(self, ssd_dir):
        ws = ssd_dir / SSD_ROOT_NAME / "03_WORKSPACE"
        for sub in ["PROXIES", "FRAMES", "TRANSCRIPTS", "ANALYSIS", "EDIT_PLANS"]:
            assert (ws / sub).exists(), f"Missing workspace subdir: {sub}"

    def test_exports_dir_exists(self, ssd_dir):
        assert (ssd_dir / SSD_ROOT_NAME / "04_EXPORTS").exists()

    def test_assets_dirs_exist(self, ssd_dir):
        assets = ssd_dir / SSD_ROOT_NAME / "05_ASSETS"
        for sub in ["LUTS", "MUSIC", "SOUND_EFFECTS", "BRANDING"]:
            assert (assets / sub).exists(), f"Missing assets subdir: {sub}"


class TestSSDVerification:
    """Test SSD connection verification."""

    def test_simulated_ssd_verified(self, ssd_manager):
        info = ssd_manager.verify_ssd()
        assert info.is_verified
        assert info.volume_name == "SIMULATED_SSD"

    def test_ssd_root_property(self, ssd_manager):
        root = ssd_manager.ssd_root
        assert root is not None
        assert root.name == SSD_ROOT_NAME

    def test_incoming_dir_property(self, ssd_manager):
        incoming = ssd_manager.incoming_dir
        assert incoming is not None
        assert incoming.name == "01_INCOMING"

    def test_originals_dir_property(self, ssd_manager):
        originals = ssd_manager.originals_dir
        assert originals is not None
        assert originals.name == "02_ORIGINALS"

    def test_get_status_connected(self, ssd_manager):
        status, info = ssd_manager.get_status()
        assert status == SSDStatus.CONNECTED
        assert info is not None

    def test_unconfigured_ssd_raises(self, tmp_path):
        """An unconfigured SSD manager should raise on verify."""
        import revx.storage.ssd_manager as ssd_mod
        original_config = ssd_mod.SSD_CONFIG_FILE
        ssd_mod.SSD_CONFIG_FILE = tmp_path / "nonexistent_config.json"
        try:
            mgr = SSDManager()
            with pytest.raises(RuntimeError, match="No SSD configured"):
                mgr.verify_ssd()
        finally:
            ssd_mod.SSD_CONFIG_FILE = original_config


class TestSSDStorageMonitoring:
    """Test storage level monitoring."""

    def test_check_storage_returns_ok(self, ssd_manager):
        result = ssd_manager.check_storage()
        assert result["status"] in ("ok", "warning", "critical")
        assert result["free_gb"] > 0
        assert result["total_gb"] > 0

    def test_check_storage_has_message(self, ssd_manager):
        result = ssd_manager.check_storage()
        assert "message" in result
        assert len(result["message"]) > 0


class TestInternalDirectories:
    """Test internal Mac storage directory creation."""

    def test_internal_dirs_created(self):
        """Verify internal app support dirs are created."""
        from revx.constants import INTERNAL_DIRS
        # SSDManager.__init__ calls _ensure_internal_dirs
        # In testing, these point to real ~/Library/Application Support/REVXStudio/
        # We just verify the method works without error
        SSDManager._ensure_internal_dirs()
        for d in INTERNAL_DIRS:
            assert d.exists(), f"Missing internal dir: {d}"


class TestSSDSafety:
    """Test safety checks for SSD operations."""

    def test_reject_home_directory(self, tmp_path):
        """Should reject paths under home directory."""
        import revx.storage.ssd_manager as ssd_mod
        original_config = ssd_mod.SSD_CONFIG_FILE
        ssd_mod.SSD_CONFIG_FILE = tmp_path / "test_config.json"
        try:
            mgr = SSDManager()
            with pytest.raises(ValueError, match="internal storage"):
                mgr.setup_ssd(Path.home() / "Documents")
        finally:
            ssd_mod.SSD_CONFIG_FILE = original_config

    def test_reject_nonexistent_path(self, tmp_path):
        import revx.storage.ssd_manager as ssd_mod
        original_config = ssd_mod.SSD_CONFIG_FILE
        ssd_mod.SSD_CONFIG_FILE = tmp_path / "test_config.json"
        try:
            mgr = SSDManager()
            with pytest.raises(FileNotFoundError):
                mgr.setup_ssd("/Volumes/NonExistentDrive12345")
        finally:
            ssd_mod.SSD_CONFIG_FILE = original_config

    def test_reject_unmounted_directory(self, tmp_path):
        """An unmounted directory outside HOME must still fail mount verification."""
        import revx.storage.ssd_manager as ssd_mod
        original_config = ssd_mod.SSD_CONFIG_FILE
        ssd_mod.SSD_CONFIG_FILE = tmp_path / "test_config.json"
        try:
            mgr = SSDManager()
            with pytest.raises(ValueError, match="not a mounted volume"):
                mgr.setup_ssd("/tmp")
        finally:
            ssd_mod.SSD_CONFIG_FILE = original_config

    def test_wrong_uuid_same_name_rejected(self, tmp_path):
        """A different volume with the same name but wrong UUID must never match."""
        from unittest.mock import patch

        import revx.storage.ssd_manager as ssd_mod

        original_config = ssd_mod.SSD_CONFIG_FILE
        cfg = tmp_path / "test_config.json"
        cfg.write_text(
            json.dumps(
                {
                    "volume_uuid": "EXPECTED-UUID-1111",
                    "volume_name": "REVX_SSD",
                    "volume_path": "/Volumes/REVX_SSD",
                    "revx_volume_id": "abc123",
                    "simulated": False,
                }
            )
        )
        ssd_mod.SSD_CONFIG_FILE = cfg
        try:
            mgr = SSDManager()
            with patch.object(
                SSDManager,
                "list_external_volumes",
                return_value=[
                    {
                        "name": "REVX_SSD",
                        "path": "/Volumes/REVX_SSD",
                        "uuid": "DIFFERENT-UUID-9999",
                        "mount_point": "/Volumes/REVX_SSD",
                    }
                ],
            ), pytest.raises(RuntimeError, match="not connected"):
                mgr.verify_ssd()
        finally:
            ssd_mod.SSD_CONFIG_FILE = original_config

    def test_ensure_day_export_dirs(self, ssd_manager):
        from revx.constants import EXPORT_SUBDIRS
        export_root = ssd_manager.ensure_day_export_dirs("DAY_001")
        assert export_root.exists()
        for sub in EXPORT_SUBDIRS:
            assert (export_root / sub).exists()

    def test_get_volume_info_ignores_disk_images_and_readonly(self, tmp_path):
        import plistlib
        from types import SimpleNamespace
        from unittest.mock import patch

        dmg_plist = plistlib.dumps({
            "Internal": False,
            "BusProtocol": "Disk Image",
            "WritableVolume": False,
            "VolumeName": "Claude",
            "VolumeUUID": "DMG-UUID",
        })
        with patch(
            "revx.storage.ssd_manager.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=dmg_plist),
        ):
            assert SSDManager._get_volume_info(tmp_path) is None

        usb_plist = plistlib.dumps({
            "Internal": False,
            "BusProtocol": "USB",
            "WritableVolume": True,
            "VolumeName": "NISHANT",
            "VolumeUUID": "USB-UUID",
            "MountPoint": str(tmp_path),
            "FilesystemName": "APFS",
        })
        with patch(
            "revx.storage.ssd_manager.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=usb_plist),
        ):
            info = SSDManager._get_volume_info(tmp_path)
            assert info is not None
            assert info["name"] == "NISHANT"
            assert info["uuid"] == "USB-UUID"
