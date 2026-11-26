# REVX Studio — Troubleshooting & Recovery Guide

## Quick Diagnostics

Run the built-in diagnostic command first:

```bash
cd /Users/nishantjambhulkar/code/revx-studio
source .venv/bin/activate
revx diag
```

Inspect logs on internal storage:
```bash
tail -n 100 ~/Library/Application\ Support/REVXStudio/logs/revx_studio.log
```

## Common Issues & Recovery

### 1. SSD Shows "Disconnected" Even Though Drive Is Plugged In
- **Cause**: Volume UUID changed after reformatting, or macOS mounted the drive under a different name, or `.revx_volume.json` was removed.
- **Check**:
  ```bash
  ls -la /Volumes/
  diskutil info /Volumes/<DriveName> | grep -E "Volume Name|Volume UUID|Internal"
  ```
- **Fix**: Re-run `revx setup-ssd /Volumes/<DriveName>`. Existing folders and files are preserved.

### 2. "Path is not a mounted volume" During Setup
- **Cause**: A plain folder exists at `/Volumes/<Name>` instead of an actual mounted external drive, or the path points to internal storage.
- **Fix**: Unmount/eject cleanly, remove any stale empty folder under `/Volumes/` (only if not a mount point!), reconnect the physical SSD, and re-run `revx setup-ssd`.

### 3. Footage Dropped in `01_INCOMING` Did Not Create a Job
- **Check**:
  1. Verify the file extension is `.mp4`, `.MP4`, `.mov`, or `.MOV` and filename does not start with `.` (macOS AppleDouble `._*` files are intentionally ignored).
  2. Ensure the file is non-zero bytes and finished copying (`StabilityChecker` waits 10s of unchanged size).
  3. Check `revx status` to see if an active job is currently frozen (`INGESTING` .. `QUALITY_CHECK`) — late files arriving while a day is in flight are held in `RECOVERY_FLAGGED` so they do not corrupt the active edit.

### 4. "REVX Studio is already running" or Stale PID Lock
- **Check**: `revx status` or `ps aux | grep revx`
- **Fix**: Run `revx stop`. If the previous process crashed without cleanup, `revx stop` or `revx start` automatically clears a stale `~/Library/Application Support/REVXStudio/revx.pid`.

### 5. Critical Disk Space Pause (`< 20 GB` free)
- **Behavior**: REVX Studio pauses ingestion/processing to protect footage and transitions the active job to `NEEDS_ATTENTION`.
- **Fix**: Move older archived exports to your archive drive (`06_ARCHIVE` or external archive volume) — never delete originals prematurely — then restart `revx stop && revx start`.

### 6. Database Integrity Verification
```bash
sqlite3 ~/Library/Application\ Support/REVXStudio/database/revx_studio.db "PRAGMA integrity_check;"
```
Should return `ok`. Original camera files on the external SSD remain untouched regardless of database state.
