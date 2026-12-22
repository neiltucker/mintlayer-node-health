# Mintlayer Node Health Monitor

Lightweight, read-only health parser and FastAPI HTTP endpoint for systemd-managed Mintlayer Core nodes (e.g., `mintlayer-node@mainnet.service`).

## Features

- **Invocation-scoped journald parsing:** Reads logs for the active `InvocationID` (with fallback to `--boot=0` and legacy log files) so pre-restart errors do not poison current health.
- **Normalized `x.y.z` versioning:** Normalizes build metadata strings (such as `1.5.1+3c8020041ea2`) to `x.y.z` while preserving `version_build` when present.
- **Dynamic release checks:** Queries the GitHub Releases API with caching (and supports disabling via `ML_SKIP_RELEASE_CHECK=1`). Never hardcodes release fallbacks.
- **Peers:** Lists outbound peers with address, type, version and connection time, plus recently closed and failed connections, from the node's logs. With access to the node's RPC it also lists inbound peers, ping times and ban scores.
- **Privacy:** Peer IP addresses are masked in the API and dashboard unless you turn them on.
- **Health history:** Keeps an hourly summary for 30 days.
- **Sync detection:** Reports `syncing` while the node is catching up, based on the age of the blocks it accepts.
- **False-positive filtering:** Separates informational IBD reckless-mode warnings (`ibd_reckless_mode_warning`) from actual database errors or panics.
- **Staleness detection:** Reports `stale` in `/status` and `/health` when `mintlayer-health.log` stops updating.
- **Safe-by-default API binding:** Binds to `127.0.0.1:3033` by default; CORS is disabled unless explicitly configured.

## Requirements

- Ubuntu / Linux with `systemd` and `journalctl`
- Python 3.9+
- Python packages listed in `requirements.txt`

## Installation

These steps are for a node installed from the official Mintlayer Core packages (`mintlayer-node@mainnet.service`) with default settings. Download or clone this repository, then:

```bash
cd mintlayer-node-health
sudo ./install.sh
```

Then open `http://127.0.0.1:3033/` in a browser. On Ubuntu or Debian, `python3-venv` must be installed first.

| Option | Effect |
| --- | --- |
| `--pool-id <pool>` | Add a link to your staking pool to the dashboard |
| `--show-peer-ips` | Show full peer IP addresses instead of masked ones |
| `--chain testnet` | Monitor `mintlayer-node@testnet.service` instead |
| `--uninstall` | Remove the services and program; settings and data are kept |

The installer finds the node's user from its service and sets up two services that start at boot:

| Service | Runs as | Purpose |
| --- | --- | --- |
| `mintlayer-health-parser` | the node's user (`mintlayer`) | Reads the log and the node's peer list |
| `mintlayer-health-api` | `mintlayer-health` | Serves the API and dashboard; can't read the node's RPC login |

- **Settings:** `/etc/mintlayer-health.env`. After a change, run `sudo systemctl restart mintlayer-health-parser mintlayer-health-api`.
- **Data:** `/var/lib/mintlayer-health`
- **Logs:** `sudo journalctl -u mintlayer-health-parser -u mintlayer-health-api`
- **Upgrade:** run `install.sh` from the new version. Settings and history are kept.

The installer changes nothing in the node, its settings or its data.

## Manual Setup

For other setups, or to try it without installing:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

If running as a non-root user, ensure read access to `journald`:

```bash
sudo usermod -aG systemd-journal "$USER"
# Re-login for group membership to take effect
```

Start the parser:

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
| `/` | Opens the dashboard in a browser; lists the endpoints for other clients |
| `/health` | Latest health snapshot |
| `/health/raw` | Latest snapshot exactly as the parser wrote it, plus `_meta` |
| `/health/history?limit=100` | Recent snapshots, oldest first (limit 1 to 2000) |
| `/health/hourly?hours=48` | Health per hour, oldest first (hours 1 to 720) |
| `/peers` | Connected peers, and connections closed or failed in the last 24 hours |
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
| `ML_RPC_LOOKUP` | `auto` | Get peers from the node's RPC when possible; `off` to use only the log (parser) |
| `ML_RPC_CREDENTIALS_FILE` | the node's cookie file | File with a fixed RPC login, if your node has one (parser) |
| `ML_RPC_URL` | `http://127.0.0.1:3030` (testnet unit: port `13030`) | Node RPC address; must be on this machine (parser) |
| `ML_SHOW_PEER_IPS` | `false` | Show full peer IP addresses (API) |
| `ML_POOL_ID` | *(empty)* | Your staking pool ID, to add a link to it on the dashboard (API) |
| `ML_EXPLORER_URL` | `https://explorer.mintlayer.org` | Explorer used for that link (API) |
| `ML_API_HOST` | `127.0.0.1` | FastAPI bind address |
| `ML_API_PORT` | `3033` | FastAPI listen port |
| `ML_CORS_ORIGINS` | *(empty)* | Comma-separated origins to enable CORS |

Without the installer, set `ML_LOG_DIR`, `ML_HEALTH_LOG_NAME` and `ML_POLL_INTERVAL` to the same values for both the parser and the API.

The parser writes `mintlayer-health.log`, `mintlayer-peers.json` and `mintlayer-health-hourly.json` to `ML_LOG_DIR`. The peers file holds full IP addresses and is readable only by the user and group running the parser. For a manual setup, run the API as the same user.

## Inbound Peers and the Node RPC

The node logs only outbound peers at its normal log level. To list all peers, the parser asks the node through its RPC. **No setup is needed:** each time the node starts, it writes a login to a file called `.cookie` in its data directory, and the parser uses that file if it is allowed to read it. Only the node's own user is, which is why the installer runs the parser as that user.

This login gives full control of the node's RPC, not just read access. The parser makes a single call with it, `p2p_get_connected_peers`, and only to an address on this machine. Please don't change the permissions of the cookie file.

If the parser can't use the RPC, it lists outbound peers from the log, and the dashboard says why. To turn the RPC lookup off, set `ML_RPC_LOOKUP=off`.

If your node was set up with a fixed RPC username and password, it has no cookie file. Put them in a file as `username:password`, readable only by the parser's user (`chmod 600`), and set `ML_RPC_CREDENTIALS_FILE` to its path.

## Network Access

The API has no authentication and listens on `127.0.0.1` only. The dashboard and `/peers` show information about your node and its peers, so be careful with `ML_SHOW_PEER_IPS` once others can reach the API. To let a monitoring server reach it, set `ML_API_HOST=0.0.0.0` for the API and restrict the port with `ufw`:

```bash
./open_health_port.sh <monitoring-server-IP>
```

The parser itself makes one kind of outgoing request, the GitHub release lookup. Set `ML_SKIP_RELEASE_CHECK=1` to turn it off. It reads the node's peer list through the local RPC, and never reads wallet files. The dashboard loads nothing from other sites.
