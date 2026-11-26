"""External SSD and Archive Drive management for REVX Studio.

Handles SSD detection, UUID/marker verification, directory structure creation,
long-term archive drive configuration, and storage monitoring on macOS.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import plistlib
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Optional

from revx.constants import (
    ARCHIVE_CONFIG_FILE,
    ARCHIVE_VOLUME_MARKER,
    CONFIG_DIR,
    EXPORT_SUBDIRS,
    INTERNAL_DIRS,
    SSD_DIRS,
    SSD_ROOT_NAME,
    SSD_VOLUME_MARKER,
    STORAGE_CRITICAL_GB,
    STORAGE_WARNING_GB,
)
from revx.models import SSDInfo, SSDStatus

logger = logging.getLogger("revx.storage.ssd")

SSD_CONFIG_FILE = CONFIG_DIR / "ssd_config.json"


class SSDManager:
    """Manages the external SSD and optional archive drive for REVX Studio.

    Responsibilities:
      - Detect and verify the configured external SSD volume via diskutil UUID
        and on-volume marker file so a missing SSD is never mistaken for an
        empty directory.
      - Create the standard REVX_STUDIO directory structure.
      - Support an optional long-term archive drive.
      - Monitor free space and enforce storage thresholds.
    """

    def __init__(self) -> None:
        self._configured_uuid: Optional[str] = None
        self._configured_volume: Optional[str] = None
        self._configured_revx_id: Optional[str] = None
        self._configured_path: Optional[Path] = None
        self._simulated_mode: bool = False
        self._ssd_info: Optional[SSDInfo] = None

        self._archive_config: Optional[dict] = None

        self._ensure_internal_dirs()
        self._load_config()
        self._load_archive_config()

    # ── Internal directory setup ──────────────────────────────────

    @staticmethod
    def _ensure_internal_dirs() -> None:
        """Create application support directories on internal storage."""
        for d in INTERNAL_DIRS:
            d.mkdir(parents=True, exist_ok=True)

    # ── Configuration persistence ─────────────────────────────────

    def _load_config(self) -> None:
        """Load persisted SSD configuration."""
        if SSD_CONFIG_FILE.exists():
            try:
                data = json.loads(SSD_CONFIG_FILE.read_text(encoding="utf-8"))
                self._configured_uuid = data.get("volume_uuid") or None
                self._configured_volume = data.get("volume_name") or None
                self._configured_revx_id = data.get("revx_volume_id") or None
                vol_path = data.get("volume_path")
                self._configured_path = Path(vol_path) if vol_path else None
                self._simulated_mode = bool(data.get("simulated", False))
                logger.info(
                    "Loaded SSD config: volume=%s uuid=%s simulated=%s",
                    self._configured_volume,
                    self._configured_uuid,
                    self._simulated_mode,
                )
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                logger.warning("Corrupt SSD config, ignoring: %s", exc)

    def _save_config(self, info: SSDInfo) -> None:
        """Persist the SSD configuration on internal Mac storage."""
        SSD_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        SSD_CONFIG_FILE.write_text(
            json.dumps(
                {
                    "volume_uuid": info.volume_uuid,
                    "volume_name": info.volume_name,
                    "volume_path": str(info.volume_path),
                    "revx_volume_id": info.revx_volume_id,
                    "simulated": info.is_simulated,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        logger.info("Saved SSD config for volume %s", info.volume_name)

    def _load_archive_config(self) -> None:
        """Load persisted archive drive configuration."""
        if ARCHIVE_CONFIG_FILE.exists():
            try:
                self._archive_config = json.loads(
                    ARCHIVE_CONFIG_FILE.read_text(encoding="utf-8")
                )
            except (json.JSONDecodeError, TypeError) as exc:
                logger.warning("Corrupt archive config, ignoring: %s", exc)

    # ── macOS volume discovery ────────────────────────────────────

    @staticmethod
    def list_external_volumes() -> list[dict]:
        """List mounted external volumes by scanning /Volumes with diskutil.

        Returns:
            List of dicts with keys: name, path, uuid, mount_point, filesystem.
        """
        volumes: list[dict] = []
        volumes_dir = Path("/Volumes")
        if not volumes_dir.exists():
            return volumes

        for entry in sorted(volumes_dir.iterdir()):
            if not entry.is_dir() or entry.name == "Macintosh HD":
                continue
            if entry.is_symlink():
                continue
            if not os.path.ismount(entry):
                continue
            vol_info = SSDManager._get_volume_info(entry)
            if vol_info:
                volumes.append(vol_info)

        return volumes

    @staticmethod
    def _get_volume_info(mount_point: Path) -> Optional[dict]:
        """Get volume UUID and external status via diskutil info -plist."""
        try:
            result = subprocess.run(
                ["diskutil", "info", "-plist", str(mount_point)],
                capture_output=True,
                timeout=10,
            )
            if result.returncode != 0:
                return None

            plist_data = plistlib.loads(result.stdout)
            is_internal = plist_data.get("Internal", False)
            bus_protocol = plist_data.get("BusProtocol", "")
            writable = plist_data.get("WritableVolume", True)
            if is_internal or bus_protocol == "Disk Image" or writable is False:
                return None

            volume_uuid = (
                plist_data.get("VolumeUUID")
                or plist_data.get("DiskUUID")
                or ""
            )
            volume_name = plist_data.get("VolumeName") or mount_point.name
            actual_mount = plist_data.get("MountPoint") or str(mount_point)
            filesystem = plist_data.get("FilesystemName") or plist_data.get("FilesystemType", "")

            return {
                "name": volume_name,
                "path": actual_mount,
                "uuid": volume_uuid,
                "mount_point": actual_mount,
                "filesystem": filesystem,
                "bus_protocol": bus_protocol,
            }
        except Exception as exc:
            logger.debug("Could not get info for %s: %s", mount_point, exc)
            return None

    @staticmethod
    def _validate_external_mount(volume_path: Path) -> dict:
        """Validate that volume_path is a writable, mounted external volume."""
        if not volume_path.exists():
            raise FileNotFoundError(f"Volume not found: {volume_path}")
        if not volume_path.is_dir():
            raise ValueError(f"Not a directory: {volume_path}")

        resolved = volume_path.resolve()
        resolved_str = str(resolved)
        home_str = str(Path.home().resolve())

        if resolved_str == "/" or resolved_str.startswith(home_str):
            raise ValueError(
                f"Path appears to be on internal storage: {volume_path}. "
                "Please specify an external SSD volume."
            )

        if not os.path.ismount(resolved):
            raise ValueError(
                f"Path is not a mounted volume: {volume_path}. "
                "Refusing to treat an unmounted directory as an external SSD."
            )

        vol_info = SSDManager._get_volume_info(resolved)
        if not vol_info:
            raise ValueError(
                f"Volume {volume_path} could not be verified as an external disk via diskutil."
            )

        # Verify writable
        test_file = resolved / ".revx_write_test"
        try:
            test_file.write_text("test", encoding="utf-8")
            test_file.unlink()
        except OSError as exc:
            raise PermissionError(f"Volume is not writable: {exc}") from exc

        return vol_info

    @staticmethod
    def _write_volume_marker(marker_path: Path, payload: dict) -> None:
        """Write or update an on-volume identity marker JSON file."""
        marker_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @staticmethod
    def _read_volume_marker(marker_path: Path) -> Optional[dict]:
        """Read an on-volume identity marker JSON file if valid."""
        if not marker_path.exists():
            return None
        try:
            return json.loads(marker_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    # ── SSD setup and verification ────────────────────────────────

    def setup_ssd(self, volume_path: str | Path) -> SSDInfo:
        """Configure a mounted external volume as the REVX Studio SSD.

        Args:
            volume_path: Path to the mounted external volume (e.g., /Volumes/REVX_SSD).

        Returns:
            SSDInfo with the configured volume details.

        Raises:
            FileNotFoundError: If the volume path doesn't exist.
            PermissionError: If the volume is not writable.
            ValueError: If the path is on internal storage or not a mount point.
        """
        vol_path = Path(volume_path)
        vol_info = self._validate_external_mount(vol_path)

        mount_point = Path(vol_info["mount_point"])
        volume_uuid = vol_info["uuid"]
        volume_name = vol_info["name"]
        usage = shutil.disk_usage(mount_point)

        # Create REVX_STUDIO root and all subdirectories
        ssd_root = mount_point / SSD_ROOT_NAME
        ssd_root.mkdir(exist_ok=True)
        for subdir in SSD_DIRS:
            (ssd_root / subdir).mkdir(parents=True, exist_ok=True)

        # Preserve existing revx_volume_id if re-registering an existing REVX SSD
        marker_path = ssd_root / SSD_VOLUME_MARKER
        existing_marker = self._read_volume_marker(marker_path)
        revx_volume_id = (
            existing_marker.get("revx_volume_id")
            if existing_marker and existing_marker.get("revx_volume_id")
            else uuid.uuid4().hex
        )

        self._write_volume_marker(
            marker_path,
            {
                "revx_volume_id": revx_volume_id,
                "volume_uuid": volume_uuid,
                "volume_name": volume_name,
                "configured_at": datetime.datetime.now().isoformat(),
            },
        )

        info = SSDInfo(
            volume_path=mount_point,
            volume_name=volume_name,
            volume_uuid=volume_uuid,
            revx_volume_id=revx_volume_id,
            total_bytes=usage.total,
            free_bytes=usage.free,
            is_verified=True,
            is_simulated=False,
        )

        self._configured_uuid = volume_uuid or None
        self._configured_volume = volume_name
        self._configured_revx_id = revx_volume_id
        self._configured_path = mount_point
        self._simulated_mode = False
        self._ssd_info = info
        self._save_config(info)

        logger.info(
            "SSD configured: %s (UUID=%s, %.1f GB free / %.1f GB total)",
            volume_name,
            volume_uuid or "marker-only",
            info.free_gb,
            info.total_gb,
        )
        return info

    def setup_ssd_simulated(self, base_path: Path) -> SSDInfo:
        """Configure a local directory to simulate an SSD (for automated tests).

        Args:
            base_path: Local directory to use as the simulated SSD root.

        Returns:
            SSDInfo for the simulated volume.
        """
        base_path.mkdir(parents=True, exist_ok=True)
        ssd_root = base_path / SSD_ROOT_NAME
        ssd_root.mkdir(exist_ok=True)
        for subdir in SSD_DIRS:
            (ssd_root / subdir).mkdir(parents=True, exist_ok=True)

        revx_volume_id = f"sim-{uuid.uuid4().hex[:12]}"
        marker_path = ssd_root / SSD_VOLUME_MARKER
        self._write_volume_marker(
            marker_path,
            {
                "revx_volume_id": revx_volume_id,
                "volume_uuid": "sim-test-uuid",
                "volume_name": "SIMULATED_SSD",
                "configured_at": datetime.datetime.now().isoformat(),
            },
        )

        usage = shutil.disk_usage(base_path)
        info = SSDInfo(
            volume_path=base_path,
            volume_name="SIMULATED_SSD",
            volume_uuid="sim-test-uuid",
            revx_volume_id=revx_volume_id,
            total_bytes=usage.total,
            free_bytes=usage.free,
            is_verified=True,
            is_simulated=True,
        )
        self._configured_uuid = info.volume_uuid
        self._configured_volume = info.volume_name
        self._configured_revx_id = revx_volume_id
        self._configured_path = base_path
        self._simulated_mode = True
        self._ssd_info = info
        self._save_config(info)
        return info

    def verify_ssd(self) -> SSDInfo:
        """Verify the configured SSD is currently connected and authentic.

        Never relies on stale cached state for real volumes; always checks
        diskutil mount/UUID and the on-volume marker file.

        Returns:
            SSDInfo if verified.

        Raises:
            RuntimeError: If no SSD is configured, disconnected, or mismatched.
        """
        if not self.is_configured:
            raise RuntimeError(
                "No SSD configured. Run setup_ssd() first or use the dashboard."
            )

        # Clear cached info until re-verified
        self._ssd_info = None

        if self._simulated_mode:
            if not self._configured_path:
                raise RuntimeError("Simulated SSD path missing.")
            ssd_root = self._configured_path / SSD_ROOT_NAME
            marker = self._read_volume_marker(ssd_root / SSD_VOLUME_MARKER)
            if not ssd_root.exists() or not marker:
                raise RuntimeError("Simulated SSD is disconnected or missing marker.")
            if (
                self._configured_revx_id
                and marker.get("revx_volume_id") != self._configured_revx_id
            ):
                raise RuntimeError("Simulated SSD volume ID mismatch.")

            usage = shutil.disk_usage(self._configured_path)
            info = SSDInfo(
                volume_path=self._configured_path,
                volume_name=self._configured_volume or "SIMULATED_SSD",
                volume_uuid=self._configured_uuid or "sim-test-uuid",
                revx_volume_id=self._configured_revx_id,
                total_bytes=usage.total,
                free_bytes=usage.free,
                is_verified=True,
                is_simulated=True,
            )
            self._ssd_info = info
            return info

        # Real macOS external volume verification via diskutil + mount + marker
        volumes = self.list_external_volumes()
        for vol in volumes:
            vol_uuid = vol.get("uuid", "")
            vol_name = vol.get("name", "")
            mount_point = Path(vol["path"])

            if self._configured_uuid:
                # Strict UUID matching prevents colliding with a different drive of same name
                if vol_uuid != self._configured_uuid:
                    continue
            else:
                if vol_name != self._configured_volume:
                    continue

            if not os.path.ismount(mount_point):
                continue

            ssd_root = mount_point / SSD_ROOT_NAME
            if not ssd_root.exists():
                raise RuntimeError(
                    f"SSD mounted at {mount_point} but REVX_STUDIO directory is missing."
                )

            marker = self._read_volume_marker(ssd_root / SSD_VOLUME_MARKER)
            if not marker:
                raise RuntimeError(
                    f"SSD at {mount_point} is missing {SSD_VOLUME_MARKER} verification file."
                )
            if (
                self._configured_revx_id
                and marker.get("revx_volume_id") != self._configured_revx_id
            ):
                raise RuntimeError(
                    f"Volume at {mount_point} failed REVX volume ID verification."
                )

            usage = shutil.disk_usage(mount_point)
            info = SSDInfo(
                volume_path=mount_point,
                volume_name=vol_name or mount_point.name,
                volume_uuid=vol_uuid,
                revx_volume_id=marker.get("revx_volume_id"),
                total_bytes=usage.total,
                free_bytes=usage.free,
                is_verified=True,
                is_simulated=False,
            )
            self._ssd_info = info
            return info

        raise RuntimeError(
            f"Configured SSD '{self._configured_volume}' is not connected."
        )

    def get_status(self) -> tuple[SSDStatus, Optional[SSDInfo]]:
        """Check current SSD status without raising.

        Returns:
            Tuple of (SSDStatus, SSDInfo or None).
        """
        if not self.is_configured:
            return SSDStatus.UNKNOWN, None
        try:
            info = self.verify_ssd()
            return SSDStatus.CONNECTED, info
        except RuntimeError:
            return SSDStatus.DISCONNECTED, None

    # ── Archive Drive Support ─────────────────────────────────────

    def setup_archive_drive(self, volume_path: str | Path) -> SSDInfo:
        """Configure a secondary external volume for long-term archiving."""
        vol_path = Path(volume_path)
        vol_info = self._validate_external_mount(vol_path)
        mount_point = Path(vol_info["mount_point"])

        archive_root = mount_point / "REVX_ARCHIVE"
        archive_root.mkdir(exist_ok=True)
        marker_id = uuid.uuid4().hex
        self._write_volume_marker(
            archive_root / ARCHIVE_VOLUME_MARKER,
            {
                "revx_archive_id": marker_id,
                "volume_uuid": vol_info["uuid"],
                "volume_name": vol_info["name"],
                "configured_at": datetime.datetime.now().isoformat(),
            },
        )

        self._archive_config = {
            "volume_uuid": vol_info["uuid"],
            "volume_name": vol_info["name"],
            "volume_path": str(mount_point),
            "revx_archive_id": marker_id,
        }
        ARCHIVE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        ARCHIVE_CONFIG_FILE.write_text(
            json.dumps(self._archive_config, indent=2), encoding="utf-8"
        )

        usage = shutil.disk_usage(mount_point)
        return SSDInfo(
            volume_path=mount_point,
            volume_name=vol_info["name"],
            volume_uuid=vol_info["uuid"],
            revx_volume_id=marker_id,
            total_bytes=usage.total,
            free_bytes=usage.free,
            is_verified=True,
        )

    def get_archive_status(self) -> tuple[SSDStatus, Optional[SSDInfo]]:
        """Check status of the configured long-term archive drive."""
        if not self._archive_config:
            return SSDStatus.UNKNOWN, None
        target_uuid = self._archive_config.get("volume_uuid")
        target_name = self._archive_config.get("volume_name")
        target_id = self._archive_config.get("revx_archive_id")

        for vol in self.list_external_volumes():
            if target_uuid and vol.get("uuid") != target_uuid:
                continue
            if not target_uuid and vol.get("name") != target_name:
                continue
            mount_point = Path(vol["path"])
            marker = self._read_volume_marker(
                mount_point / "REVX_ARCHIVE" / ARCHIVE_VOLUME_MARKER
            )
            if marker and (not target_id or marker.get("revx_archive_id") == target_id):
                usage = shutil.disk_usage(mount_point)
                return SSDStatus.CONNECTED, SSDInfo(
                    volume_path=mount_point,
                    volume_name=vol["name"],
                    volume_uuid=vol["uuid"],
                    revx_volume_id=target_id,
                    total_bytes=usage.total,
                    free_bytes=usage.free,
                    is_verified=True,
                )
        return SSDStatus.DISCONNECTED, None

    # ── Directory helpers ─────────────────────────────────────────

    def ensure_day_export_dirs(self, day_id: str) -> Path:
        """Verify SSD and create 04_EXPORTS/DAY_NNN/ subdirectories.

        Returns:
            Path to 04_EXPORTS/DAY_NNN.
        """
        info = self.verify_ssd()
        day_export_root = info.volume_path / SSD_ROOT_NAME / "04_EXPORTS" / day_id
        for sub in EXPORT_SUBDIRS:
            (day_export_root / sub).mkdir(parents=True, exist_ok=True)
        return day_export_root

    @property
    def is_configured(self) -> bool:
        """Whether an SSD has been configured."""
        return bool(
            self._configured_uuid
            or self._configured_volume
            or self._configured_revx_id
        )

    @property
    def ssd_root(self) -> Optional[Path]:
        """Path to the REVX_STUDIO root on the verified SSD, or None."""
        if self._ssd_info and self._ssd_info.is_verified:
            return self._ssd_info.volume_path / SSD_ROOT_NAME
        return None

    @property
    def incoming_dir(self) -> Optional[Path]:
        root = self.ssd_root
        return root / "01_INCOMING" if root else None

    @property
    def originals_dir(self) -> Optional[Path]:
        root = self.ssd_root
        return root / "02_ORIGINALS" if root else None

    @property
    def workspace_dir(self) -> Optional[Path]:
        root = self.ssd_root
        return root / "03_WORKSPACE" if root else None

    @property
    def exports_dir(self) -> Optional[Path]:
        root = self.ssd_root
        return root / "04_EXPORTS" if root else None

    @property
    def assets_dir(self) -> Optional[Path]:
        root = self.ssd_root
        return root / "05_ASSETS" if root else None

    @property
    def archive_dir(self) -> Optional[Path]:
        root = self.ssd_root
        return root / "06_ARCHIVE" if root else None

    # ── Storage monitoring ────────────────────────────────────────

    def check_storage(self) -> dict:
        """Check SSD storage levels and return a status report."""
        status, info = self.get_status()
        if status != SSDStatus.CONNECTED or info is None:
            return {
                "free_gb": 0.0,
                "total_gb": 0.0,
                "used_gb": 0.0,
                "status": "disconnected",
                "message": "SSD is not connected",
            }

        free_gb = info.free_gb
        if free_gb < STORAGE_CRITICAL_GB:
            return {
                "free_gb": free_gb,
                "total_gb": info.total_gb,
                "used_gb": info.used_gb,
                "status": "critical",
                "message": f"CRITICAL: Only {free_gb:.1f} GB free. Production paused.",
            }
        if free_gb < STORAGE_WARNING_GB:
            return {
                "free_gb": free_gb,
                "total_gb": info.total_gb,
                "used_gb": info.used_gb,
                "status": "warning",
                "message": f"WARNING: Only {free_gb:.1f} GB free on SSD.",
            }
        return {
            "free_gb": free_gb,
            "total_gb": info.total_gb,
            "used_gb": info.used_gb,
            "status": "ok",
            "message": f"{free_gb:.1f} GB available.",
        }

    def has_sufficient_space(self) -> tuple[bool, str]:
        """Return whether the SSD has enough free space to run production."""
        report = self.check_storage()
        if report["status"] in ("disconnected", "critical"):
            return False, report["message"]
        return True, report["message"]
