# Mac Setup Guide (Apple Silicon M4)

## Prerequisites

1. **macOS** on Apple Silicon (verified on macOS 27.2.1, Apple M4).
2. **Homebrew + FFmpeg**:
   ```bash
   brew install ffmpeg
   ffmpeg -version
   ffmpeg -hide_banner -encoders | grep videotoolbox
   ```
3. **uv** (Python package manager):
   ```bash
   brew install uv
   ```
4. **Claude Code CLI** (personally authenticated via subscription — no Anthropic API key required):
   ```bash
   claude --version
   claude auth status
   ```

## Installation

```bash
cd /Users/nishantjambhulkar/code/revx-studio
uv venv .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

## Configure External SSD

Connect your external SSD (mounted under `/Volumes/<YourSSDName>`) and run:

```bash
revx setup-ssd /Volumes/<YourSSDName>
```

This records the volume's UUID and creates `REVX_STUDIO/` with:
- `01_INCOMING/`
- `02_ORIGINALS/`
- `03_WORKSPACE/{PROXIES,FRAMES,TRANSCRIPTS,ANALYSIS,EDIT_PLANS}`
- `04_EXPORTS/`
- `05_ASSETS/{LUTS,MUSIC,SOUND_EFFECTS,BRANDING}`
- `06_ARCHIVE/`

Optional long-term archive drive:
```bash
revx setup-archive /Volumes/<YourArchiveDrive>
```

## Daily Operation Commands

- **Start**: `./scripts/start.sh` (or `revx start`)
- **Dashboard**: Open `http://127.0.0.1:8765`
- **Status**: `revx status`
- **Diagnostics**: `./scripts/diag.sh` (or `revx diag`)
- **Stop**: `./scripts/stop.sh` (or `revx stop`)

## Optional `launchd` Auto-Start at Login

1. Copy and customize `scripts/com.revx.studio.plist.template`:
   - Replace `__VENV_PYTHON__` with `/Users/nishantjambhulkar/code/revx-studio/.venv/bin/python3`
   - Replace `__REPO_PATH__` with `/Users/nishantjambhulkar/code/revx-studio`
   - Replace `__HOME__` with your home directory (`/Users/nishantjambhulkar`)
2. Save to `~/Library/LaunchAgents/com.revx.studio.plist`
3. Load with:
   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.revx.studio.plist
   ```
4. Unload with:
   ```bash
   launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.revx.studio.plist
   ```
