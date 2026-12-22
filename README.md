# Mintlayer Node Health Monitor

Lightweight, read-only health parser and FastAPI HTTP endpoint for systemd-managed Mintlayer Core nodes (e.g., `mintlayer-node@mainnet.service`).

## Features

- **Invocation-scoped journald parsing:** Reads logs for the active `InvocationID` (with fallback to `--boot=0` and legacy log files) so pre-restart errors do not poison current health.
- **Normalized `x.y.z` versioning:** Normalizes build metadata strings (such as `1.5.1+3c8020041ea2`) to `x.y.z` while preserving `version_build` when present.
- **Dynamic release checks:** Queries the GitHub Releases API with caching (and supports disabling via `ML_SKIP_RELEASE_CHECK=1`). Never hardcodes release fallbacks.
- **Outbound peer count:** Follows peers opening and closing over the whole node run, not just recent log lines. Inbound peers are not included, because the node logs them at debug level only.
- **Sync detection:** Reports `syncing` while the node is catching up, based on the age of the blocks it accepts.
- **False-positive filtering:** Separates informational IBD reckless-mode warnings (`ibd_reckless_mode_warning`) from actual database errors or panics.
- **Staleness detection:** Reports `stale` in `/status` and `/health` when `mintlayer-health.log` stops updating.
- **Safe-by-default API binding:** Binds to `127.0.0.1:3033` by default; CORS is disabled unless explicitly configured.

## Requirements

- Ubuntu / Linux with `systemd` and `journalctl`
- Python 3.9+
- Python packages listed in `requirements.txt`

## Installation

```bash
git clone https://github.com/neiltucker/mintlayer-node-health.git
cd mintlayer-node-health
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

If running as a non-root user, ensure read access to `journald`:

```bash
sudo usermod -aG systemd-journal "$USER"
# Re-login for group membership to take effect
```

## Quick Start

```bash
.venv/bin/python -u log_parser.py
```

In a second terminal:

```bash
.venv/bin/python health_api.py
```

Test endpoints:

```bash
curl -s http://127.0.0.1:3033/status | python3 -m json.tool
curl -s http://127.0.0.1:3033/health | python3 -m json.tool
```

Then open the dashboard at `http://127.0.0.1:3033/ui/`.

## Endpoints

| Endpoint | Description |
| --- | --- |
| `/health` | Latest health snapshot |
| `/health/raw` | Latest snapshot exactly as the parser wrote it, plus `_meta` |
| `/health/history?limit=100` | Recent snapshots, oldest first (limit 1 to 2000) |
| `/status` | Overall status only |
| `/debug/last-entries?count=5` | Short summary of recent entries (count 1 to 100) |
| `/ui/` | Dashboard |

All fields and status values are described in [health-schema.md](health-schema.md).

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `ML_SYSTEMD_UNIT` | `mintlayer-node@mainnet.service` | Target systemd unit |
| `ML_DAEMON_BIN` | `/usr/bin/mintlayer-node-daemon` | Path to daemon binary for `--version` fallback |
| `ML_LOG_DIR` | `~/.mintlayer/mainnet/logs` | Directory for `mintlayer-health.log` |
| `ML_HEALTH_LOG_NAME` | `mintlayer-health.log` | Health log filename |
| `ML_POLL_INTERVAL` | `30` | Seconds between log polls |
| `ML_STALL_THRESHOLD` | `900` | Seconds without a new tip before `sync_stalled` |
| `ML_SYNC_LAG_THRESHOLD` | `1800` | Age in seconds of a newly accepted block above which the node counts as `syncing` |
| `ML_JOURNAL_LINES` | `4000` | Max journal lines inspected per poll |
| `ML_ERROR_WINDOW_SECONDS` | `3600` | How long an error or panic keeps affecting health (replaces `ML_RECENT_ERROR_WINDOW`) |
| `ML_MAX_HEALTH_LOG_LINES` | `2000` | Max JSONL entries retained in health log |
| `ML_PRUNE_EVERY_N_POLLS` | `10` | Prune frequency (after initial poll) |
| `ML_PRUNE_PRE_BOOT` | `false` | Remove entries older than current service start |
| `ML_SKIP_RELEASE_CHECK` | `false` | Disable GitHub release lookup |
| `ML_RELEASE_CACHE_TTL` | `3600` | Cache TTL in seconds for release lookup |
| `ML_GITHUB_RELEASE_URL` | Mintlayer Core latest release | GitHub API URL used for the release lookup |
| `ML_STALE_AFTER_SECONDS` | 3 × `ML_POLL_INTERVAL`, at least `90` | Age at which the API reports `stale` |
| `ML_API_HOST` | `127.0.0.1` | FastAPI bind address |
| `ML_API_PORT` | `3033` | FastAPI listen port |
| `ML_CORS_ORIGINS` | *(empty)* | Comma-separated origins to enable CORS |

Set `ML_LOG_DIR`, `ML_HEALTH_LOG_NAME` and `ML_POLL_INTERVAL` to the same values for both the parser and the API.

## Network Access

The API has no authentication and listens on `127.0.0.1` only. To let a monitoring server reach it, set `ML_API_HOST=0.0.0.0` for the API and restrict the port with `ufw`:

```bash
./open_health_port.sh <monitoring-server-IP>
```

The parser itself makes one kind of outgoing request, the GitHub release lookup. Set `ML_SKIP_RELEASE_CHECK=1` to turn it off. It never uses the node's RPC and never reads wallet files.
