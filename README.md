# Mintlayer Node Health Monitor

Lightweight, read-only health parser and FastAPI HTTP endpoint for systemd-managed Mintlayer Core nodes (e.g., `mintlayer-node@mainnet.service`).

## Features

- **Invocation-scoped journald parsing:** Reads logs for the active `InvocationID` (with fallback to `--boot=0` and legacy log files) so pre-restart errors do not poison current health.
- **Normalized `x.y.z` versioning:** Normalizes build metadata strings (such as `1.5.1+3c8020041ea2`) to `x.y.z` while preserving `version_build` when present.
- **Dynamic release checks:** Queries the GitHub Releases API with caching (and supports disabling via `ML_SKIP_RELEASE_CHECK=1`). Never hardcodes release fallbacks.
- **False-positive filtering:** Separates informational IBD reckless-mode warnings (`ibd_reckless_mode_warning`) from actual database errors or panics.
- **Staleness detection:** Marks snapshots as stale in `/status` and `/health` when `mintlayer-health.log` stops updating.
- **Safe-by-default API binding:** Binds to `127.0.0.1:3033` by default; CORS is disabled unless explicitly configured.

## Requirements

- Ubuntu / Linux with `systemd` and `journalctl`
- Python 3.9+
- Packages: `fastapi`, `uvicorn`, `python-dateutil`

```bash
pip install fastapi uvicorn python-dateutil
```

If running as a non-root user, ensure read access to `journald`:

```bash
sudo usermod -aG systemd-journal "$USER"
# Re-login for group membership to take effect
```

## Quick Start

```bash
python3 -u log_parser.py
```

In a second terminal:

```bash
python3 health_api.py
```

Test endpoints:

```bash
curl -s http://127.0.0.1:3033/status | python3 -m json.tool
curl -s http://127.0.0.1:3033/health | python3 -m json.tool
```

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `ML_SYSTEMD_UNIT` | `mintlayer-node@mainnet.service` | Target systemd unit |
| `ML_DAEMON_BIN` | `/usr/bin/mintlayer-node-daemon` | Path to daemon binary for `--version` fallback |
| `ML_LOG_DIR` | `~/.mintlayer/mainnet/logs` | Directory for `mintlayer-health.log` |
| `ML_HEALTH_LOG_NAME` | `mintlayer-health.log` | Health log filename |
| `ML_POLL_INTERVAL` | `30` | Seconds between log polls |
| `ML_STALL_THRESHOLD` | `600` | Seconds without a new tip before `sync_stalled` |
| `ML_JOURNAL_LINES` | `4000` | Max journal lines inspected per poll |
| `ML_RECENT_ERROR_WINDOW` | `300` | Tail lines evaluated for error/panic flags |
| `ML_MAX_HEALTH_LOG_LINES` | `2000` | Max JSONL entries retained in health log |
| `ML_PRUNE_EVERY_N_POLLS` | `10` | Prune frequency (after initial poll) |
| `ML_PRUNE_PRE_BOOT` | `true` | Remove entries older than current service start |
| `ML_SKIP_RELEASE_CHECK` | `false` | Disable GitHub release lookup |
| `ML_RELEASE_CACHE_TTL` | `3600` | Cache TTL in seconds for release lookup |
| `ML_API_HOST` | `127.0.0.1` | FastAPI bind address |
| `ML_API_PORT` | `3033` | FastAPI listen port |
| `ML_CORS_ORIGINS` | *(empty)* | Comma-separated origins to enable CORS |

## Optional Static UI

If you place static dashboard files in `./ui/`, the API automatically mounts them at `/ui`.
