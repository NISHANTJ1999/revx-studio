# REVX Studio

**Autonomous AI Motorcycle Vlogging Production System**

REVX Studio automates the complete production of daily motorcycle travel vlogs using DJI Osmo Action 4 footage. You provide the footage and a one-line story note — everything else is automated.

## Quick Start

```bash
# Install
cd revx-studio
uv venv .venv && source .venv/bin/activate
uv pip install -e ".[dev]"

# Configure your external SSD
revx setup-ssd /Volumes/YourSSD

# Start REVX Studio
revx start

# Open dashboard
open http://127.0.0.1:8765
```

## Requirements

- macOS Apple Silicon (M4)
- Python 3.11+
- FFmpeg with VideoToolbox
- Claude Code CLI (authenticated)
- External SSD for media storage

## Commands

| Command | Description |
|---------|-------------|
| `revx start` | Start the server and file watcher |
| `revx stop` | Stop the running REVX Studio daemon |
| `revx status` | Show current production status |
| `revx setup-ssd /Volumes/X` | Configure the external SSD |
| `revx resume DAY_001` | Resume a failed or paused day from its last checkpoint |
| `revx install-service [--load]` | Install macOS `launchd` auto-start LaunchAgent |
| `revx uninstall-service [--unload]` | Remove macOS `launchd` LaunchAgent |
| `revx setup-discord <WEBHOOK_URL>` | Save a Discord webhook URL for phone/desktop alerts |
| `revx test-discord` | Send a test alert to macOS & Discord |
| `revx diag` | Run system diagnostics |

## Architecture

See [docs/architecture.md](docs/architecture.md) for the full system design.

## License

MIT
