"""SQLite database layer for REVX Studio production state.

Provides database access for job tracking, detected incoming files,
verified source manifests, and persistent application state.
Stored on internal Mac storage under ~/Library/Application Support/REVXStudio/database/.
"""

from __future__ import annotations

import datetime
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Optional

from revx.constants import DATABASE_DIR, DB_FILENAME, JobState

logger = logging.getLogger("revx.storage.database")

DB_PATH = DATABASE_DIR / DB_FILENAME

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_jobs (
    day_id          TEXT PRIMARY KEY,
    day_number      INTEGER NOT NULL UNIQUE,
    state           TEXT NOT NULL DEFAULT 'FOOTAGE_DETECTED',
    creative_note   TEXT,
    voice_note_path TEXT,
    clip_count      INTEGER DEFAULT 0,
    total_duration  REAL DEFAULT 0.0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    error_message   TEXT,
    retry_count     INTEGER DEFAULT 0,
    export_path     TEXT,
    metadata_json   TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS incoming_files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    day_id      TEXT,
    filename    TEXT NOT NULL,
    filepath    TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL,
    sha256      TEXT,
    status      TEXT NOT NULL DEFAULT 'DETECTED',
    detected_at TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    FOREIGN KEY (day_id) REFERENCES daily_jobs(day_id)
);

CREATE TABLE IF NOT EXISTS source_clips (
    clip_id             TEXT PRIMARY KEY,
    day_id              TEXT NOT NULL,
    source_order        INTEGER NOT NULL,
    original_filename   TEXT NOT NULL,
    original_path       TEXT NOT NULL,
    organized_path      TEXT,
    sha256              TEXT NOT NULL,
    duration_seconds    REAL NOT NULL,
    resolution          TEXT NOT NULL,
    fps                 REAL NOT NULL,
    codec               TEXT NOT NULL,
    audio_codec         TEXT,
    recording_timestamp TEXT,
    camera_clip_number  INTEGER,
    ingested_at         TEXT NOT NULL,
    metadata_json       TEXT DEFAULT '{}',
    FOREIGN KEY (day_id) REFERENCES daily_jobs(day_id)
);

CREATE TABLE IF NOT EXISTS known_hashes (
    sha256      TEXT PRIMARY KEY,
    clip_id     TEXT NOT NULL,
    filename    TEXT NOT NULL,
    added_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_clips_day ON source_clips(day_id);
CREATE INDEX IF NOT EXISTS idx_clips_order ON source_clips(day_id, source_order);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON daily_jobs(state);
CREATE INDEX IF NOT EXISTS idx_incoming_day ON incoming_files(day_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_incoming_unique_path
    ON incoming_files(filepath, COALESCE(day_id, '__RECOVERY__'));
"""


class RevxDatabase:
    """SQLite database for REVX Studio.

    Stored on internal Mac storage at:
    ~/Library/Application Support/REVXStudio/database/
    """

    def __init__(self, db_path: Optional[Path] = None):
        self._db_path = db_path or DB_PATH
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None

    def connect(self) -> None:
        """Open the database and ensure schema exists."""
        if self._conn is not None:
            return
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()
        logger.info("Database opened: %s", self._db_path)

    def close(self) -> None:
        """Close the database connection."""
        if self._conn:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if not self._conn:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._conn

    def check_integrity(self) -> bool:
        """Run SQLite PRAGMA integrity_check."""
        row = self.conn.execute("PRAGMA integrity_check").fetchone()
        return bool(row and row[0] == "ok")

    # ── Daily jobs ────────────────────────────────────────────────

    def get_next_day_number(self) -> int:
        """Return the next sequential day number."""
        row = self.conn.execute(
            "SELECT COALESCE(MAX(day_number), 0) + 1 AS next_num FROM daily_jobs"
        ).fetchone()
        return row["next_num"]

    def create_job(self, day_number: Optional[int] = None) -> str:
        """Create a new daily production job. Returns the day_id (e.g., DAY_001)."""
        if day_number is None:
            day_number = self.get_next_day_number()

        day_id = f"DAY_{day_number:03d}"
        now = datetime.datetime.now().isoformat()

        self.conn.execute(
            """INSERT INTO daily_jobs (day_id, day_number, state, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (day_id, day_number, JobState.FOOTAGE_DETECTED, now, now),
        )
        self.conn.commit()
        logger.info("Created job: %s", day_id)
        return day_id

    def get_job(self, day_id: str) -> Optional[dict]:
        """Get a job record by day_id."""
        row = self.conn.execute(
            "SELECT * FROM daily_jobs WHERE day_id = ?", (day_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_latest_job(self) -> Optional[dict]:
        """Get the most recent daily job."""
        row = self.conn.execute(
            "SELECT * FROM daily_jobs ORDER BY day_number DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def get_active_job(self) -> Optional[dict]:
        """Get the current active (non-terminal, non-paused) job."""
        active_states = tuple(JobState.ACTIVE_STATES)
        placeholders = ",".join("?" * len(active_states))
        row = self.conn.execute(
            f"SELECT * FROM daily_jobs WHERE state IN ({placeholders}) "
            "ORDER BY day_number DESC LIMIT 1",
            active_states,
        ).fetchone()
        return dict(row) if row else None

    def get_paused_ssd_jobs(self) -> list[dict]:
        """Return jobs currently paused due to SSD disconnection."""
        rows = self.conn.execute(
            "SELECT * FROM daily_jobs WHERE state = ? ORDER BY day_number DESC",
            (JobState.PAUSED_SSD_DISCONNECTED,),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_job_state(
        self, day_id: str, state: str, error_message: Optional[str] = None,
    ) -> None:
        """Transition a job to a valid state."""
        if state not in JobState.ALL_STATES:
            raise ValueError(f"Invalid job state: {state}")
        now = datetime.datetime.now().isoformat()
        self.conn.execute(
            """UPDATE daily_jobs
               SET state = ?, updated_at = ?, error_message = ?
               WHERE day_id = ?""",
            (state, now, error_message, day_id),
        )
        self.conn.commit()
        logger.info("Job %s → %s", day_id, state)

    def set_creative_note(
        self,
        day_id: str,
        note: str,
        voice_note_path: Optional[str] = None,
    ) -> None:
        """Save the user's daily creative note and optional voice note path."""
        now = datetime.datetime.now().isoformat()
        self.conn.execute(
            """UPDATE daily_jobs
               SET creative_note = ?,
                   voice_note_path = COALESCE(?, voice_note_path),
                   updated_at = ?
               WHERE day_id = ?""",
            (note, voice_note_path, now, day_id),
        )
        self.conn.commit()

    def set_export_path(self, day_id: str, export_path: str) -> None:
        """Set the export directory or final file path for a job."""
        now = datetime.datetime.now().isoformat()
        self.conn.execute(
            "UPDATE daily_jobs SET export_path = ?, updated_at = ? WHERE day_id = ?",
            (export_path, now, day_id),
        )
        self.conn.commit()

    def update_job_clips(self, day_id: str, clip_count: int, total_duration: float) -> None:
        """Update clip count and total duration for a job."""
        now = datetime.datetime.now().isoformat()
        self.conn.execute(
            """UPDATE daily_jobs
               SET clip_count = ?, total_duration = ?, updated_at = ?
               WHERE day_id = ?""",
            (clip_count, total_duration, now, day_id),
        )
        self.conn.commit()

    def update_job_metadata(self, day_id: str, updates: dict[str, Any]) -> None:
        """Merge key-value pairs into daily_jobs.metadata_json."""
        job = self.get_job(day_id)
        if not job:
            return
        try:
            current = json.loads(job.get("metadata_json") or "{}")
        except json.JSONDecodeError:
            current = {}
        current.update(updates)
        now = datetime.datetime.now().isoformat()
        self.conn.execute(
            "UPDATE daily_jobs SET metadata_json = ?, updated_at = ? WHERE day_id = ?",
            (json.dumps(current), now, day_id),
        )
        self.conn.commit()

    def get_job_metadata(self, day_id: str) -> dict[str, Any]:
        """Parse and return daily_jobs.metadata_json."""
        job = self.get_job(day_id)
        if not job:
            return {}
        try:
            return json.loads(job.get("metadata_json") or "{}")
        except json.JSONDecodeError:
            return {}

    def increment_retry(self, day_id: str) -> int:
        """Increment retry_count for a job and return the updated value."""
        self.conn.execute(
            "UPDATE daily_jobs SET retry_count = retry_count + 1 WHERE day_id = ?",
            (day_id,),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT retry_count FROM daily_jobs WHERE day_id = ?", (day_id,)
        ).fetchone()
        return row["retry_count"] if row else 0

    def list_jobs(self, limit: int = 20) -> list[dict]:
        """List recent jobs in reverse chronological order."""
        rows = self.conn.execute(
            "SELECT * FROM daily_jobs ORDER BY day_number DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Incoming file tracking ────────────────────────────────────

    def register_incoming_file(
        self,
        day_id: Optional[str],
        filename: str,
        filepath: str,
        size_bytes: int,
        status: str = "DETECTED",
        sha256: Optional[str] = None,
    ) -> bool:
        """Record an incoming file idempotently.

        Returns:
            True if a new row was inserted, False if already tracked for this day/recovery.
        """
        now = datetime.datetime.now().isoformat()
        cursor = self.conn.execute(
            """INSERT OR IGNORE INTO incoming_files
               (day_id, filename, filepath, size_bytes, sha256, status, detected_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (day_id, filename, filepath, size_bytes, sha256, status, now, now),
        )
        self.conn.commit()
        inserted = cursor.rowcount > 0
        if inserted:
            logger.info("Registered incoming file %s (day=%s, status=%s)", filename, day_id, status)
        return inserted

    def is_filepath_already_handled(self, filepath: str, size_bytes: int) -> bool:
        """Return True if this exact filepath + size is already tracked across any job."""
        row = self.conn.execute(
            """SELECT id FROM incoming_files
               WHERE filepath = ? AND size_bytes = ?
                 AND status IN ('DETECTED', 'INGESTED', 'DUPLICATE', 'RECOVERY_FLAGGED', 'DISMISSED')
               LIMIT 1""",
            (filepath, size_bytes),
        ).fetchone()
        return row is not None

    def get_incoming_files(
        self,
        day_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[dict]:
        """Query tracked incoming files."""
        clauses: list[str] = []
        params: list[object] = []
        if day_id is not None:
            clauses.append("day_id = ?")
            params.append(day_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM incoming_files {where} ORDER BY detected_at ASC, id ASC",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recovery_files(self) -> list[dict]:
        """Return incoming files flagged for controlled recovery."""
        return self.get_incoming_files(status="RECOVERY_FLAGGED")

    def get_incoming_file_by_id(self, file_id: int) -> Optional[dict]:
        """Return a single incoming_files row by primary key."""
        row = self.conn.execute(
            "SELECT * FROM incoming_files WHERE id = ?", (file_id,)
        ).fetchone()
        return dict(row) if row else None

    def update_incoming_file_status(
        self,
        filepath: str,
        status: str,
        day_id: Optional[str] = None,
        sha256: Optional[str] = None,
    ) -> None:
        """Update status (and optionally sha256) of a tracked incoming file."""
        now = datetime.datetime.now().isoformat()
        if day_id is not None:
            self.conn.execute(
                """UPDATE incoming_files
                   SET status = ?, sha256 = COALESCE(?, sha256), updated_at = ?
                   WHERE filepath = ? AND day_id = ?""",
                (status, sha256, now, filepath, day_id),
            )
        else:
            self.conn.execute(
                """UPDATE incoming_files
                   SET status = ?, sha256 = COALESCE(?, sha256), updated_at = ?
                   WHERE filepath = ?""",
                (status, sha256, now, filepath),
            )
        self.conn.commit()

    def reassign_recovery_file(self, file_id: int, target_day_id: str) -> bool:
        """Move a RECOVERY_FLAGGED incoming_files entry into an open target job."""
        now = datetime.datetime.now().isoformat()
        row = self.get_incoming_file_by_id(file_id)
        if not row or row["status"] != "RECOVERY_FLAGGED":
            return False
        self.conn.execute(
            "UPDATE incoming_files SET day_id = ?, status = 'DETECTED', updated_at = ? WHERE id = ?",
            (target_day_id, now, file_id),
        )
        self.conn.commit()
        return True

    def dismiss_recovery_file(self, file_id: int) -> bool:
        """Mark a RECOVERY_FLAGGED file as DISMISSED without deleting it from disk."""
        now = datetime.datetime.now().isoformat()
        cursor = self.conn.execute(
            "UPDATE incoming_files SET status = 'DISMISSED', updated_at = ? "
            "WHERE id = ? AND status = 'RECOVERY_FLAGGED'",
            (now, file_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    # ── Source clips ──────────────────────────────────────────────

    def add_clip(
        self,
        clip_id: str,
        day_id: str,
        source_order: int,
        original_filename: str,
        original_path: str,
        sha256: str,
        duration_seconds: float,
        resolution: str,
        fps: float,
        codec: str,
        audio_codec: Optional[str] = None,
        recording_timestamp: Optional[str] = None,
        camera_clip_number: Optional[int] = None,
        organized_path: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Add a verified source clip and register its SHA-256 hash idempotently."""
        now = datetime.datetime.now().isoformat()
        meta_str = json.dumps(metadata or {})
        self.conn.execute(
            """INSERT OR REPLACE INTO source_clips
               (clip_id, day_id, source_order, original_filename, original_path,
                organized_path, sha256, duration_seconds, resolution, fps,
                codec, audio_codec, recording_timestamp, camera_clip_number,
                ingested_at, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (clip_id, day_id, source_order, original_filename, original_path,
             organized_path, sha256, duration_seconds, resolution, fps,
             codec, audio_codec, recording_timestamp, camera_clip_number,
             now, meta_str),
        )
        self.conn.execute(
            """INSERT OR IGNORE INTO known_hashes (sha256, clip_id, filename, added_at)
               VALUES (?, ?, ?, ?)""",
            (sha256, clip_id, original_filename, now),
        )
        self.conn.commit()
        logger.info("Added clip: %s (order=%d)", clip_id, source_order)

    def get_clips_for_day(self, day_id: str) -> list[dict]:
        """Get all source clips for a day, strictly ordered by source_order."""
        rows = self.conn.execute(
            "SELECT * FROM source_clips WHERE day_id = ? ORDER BY source_order",
            (day_id,),
        ).fetchall()
        results: list[dict] = []
        for r in rows:
            d = dict(r)
            try:
                d["metadata"] = json.loads(d.get("metadata_json") or "{}")
            except json.JSONDecodeError:
                d["metadata"] = {}
            results.append(d)
        return results

    def is_duplicate_hash(self, sha256: str) -> Optional[str]:
        """Return the existing clip_id if hash is already known, else None."""
        row = self.conn.execute(
            "SELECT clip_id FROM known_hashes WHERE sha256 = ?", (sha256,)
        ).fetchone()
        return row["clip_id"] if row else None

    # ── App state (key-value) ─────────────────────────────────────

    def get_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Get a persistent key-value setting."""
        row = self.conn.execute(
            "SELECT value FROM app_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        """Persist a key-value setting."""
        self.conn.execute(
            "INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)",
            (key, value),
        )
        self.conn.commit()
