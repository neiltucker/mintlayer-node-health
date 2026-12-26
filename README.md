# Mintlayer Node Health Monitor

Lightweight, read-only health parser and FastAPI HTTP endpoint for systemd-managed Mintlayer Core nodes (e.g., `mintlayer-node@mainnet.service`).

## Features

- **Invocation-scoped journald parsing:** Reads logs for the active `InvocationID` (with fallback to `--boot=0` and legacy log files) so pre-restart errors do not poison current health.
- **Normalized `x.y.z` versioning:** Normalizes build metadata strings (such as `1.5.1+3c8020041ea2`) to `x.y.z` while preserving `version_build` when present.
- **Dynamic release checks:** Queries the GitHub Releases API with caching (and supports disabling via `ML_SKIP_RELEASE_CHECK=1`). Never hardcodes release fallbacks.
- **Peers:** Lists outbound peers with address, type, version and connection time, plus recently closed and failed connections, from the node's logs. With access to the node's RPC it also lists inbound peers, ping times and ban scores.
- **Privacy:** Peer IP addresses are masked in the API and dashboard unless you turn them on.
- **Staking (optional):** Checks that the staking wallet is running, switched on, connected and in step with the node. If not, the node is reported as `degraded`.
- **Pool blocks (optional):** Warns when your pool has found no block for an unusually long time.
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
sudo bash install.sh
```

Then open `http://127.0.0.1:3033/` in a browser. On Ubuntu or Debian, `python3-venv` must be installed first.

| Option | Effect |
| --- | --- |
| `--pool-id <pool>` | Add a link to your staking pool to the dashboard |
| `--show-peer-ips` | Show full peer IP addresses instead of masked ones |
| `--staking` | Make staking part of the node's health (see [Staking](#staking)) |
| `--staking-wallet <file>` | Also create `mintlayer-staking.service`, which keeps this wallet open and staking |
| `--staking-account <n>` | Wallet account that stakes, if not `0` |
| `--pool-check` | Warn when the pool finds no blocks; sends your pool ID to Mintlayer's public server |
| `--no-staking` | Stop monitoring staking; the staking service itself goes on |
| `--chain testnet` | Monitor `mintlayer-node@testnet.service` instead |
| `--uninstall` | Remove the services and program; settings and data are kept |

The installer finds the node's user from its service and sets up two services that start at boot:

| Service | Runs as | Purpose |
| --- | --- | --- |
| `mintlayer-health-parser` | the node's user (`mintlayer`) | Reads the log and the node's peer list |
| `mintlayer-health-api` | `mintlayer-health` | Serves the API and dashboard; can't read the node's RPC login |
| `mintlayer-staking-check` | the wallet's owner | Only with `--staking`: asks the wallet whether it is staking |

- **Settings:** `/etc/mintlayer-health.env`. After a change, run `sudo systemctl restart mintlayer-health-parser mintlayer-health-api`.
- **Data:** `/var/lib/mintlayer-health`
- **Logs:** `sudo journalctl -u mintlayer-health-parser -u mintlayer-health-api`
- **Upgrade:** run `install.sh` from the new version. Settings and history are kept, and staking is not interrupted.

The installer changes nothing in the node, its settings or its data.

## Staking

A node only follows the chain. Blocks are signed by a **wallet that is open, connected to the node and has staking switched on**. If the wallet closes, for example because the computer restarted, the node stays perfectly healthy but earns nothing. Staking monitoring is off unless you turn it on, so nodes without a pool are not affected.

**If you already run a `mintlayer-staking.service`** that starts `mintlayer-wallet-rpc-daemon`, monitor it with:

```bash
sudo bash install.sh --staking --pool-id <pool>
```

**If you don't**, the installer can create it. The wallet must not have a password, see below. Close the wallet everywhere else, then:

```bash
sudo bash install.sh --staking-wallet /home/me/my-wallet --pool-id <pool>
sudo mintlayer-staking start
```

The service runs as the owner of the wallet file. It starts with the node, and restarts with it. An existing `mintlayer-staking.service` is never replaced or removed.

> **Never stake the same pool from two computers.** Stop the other one first.

### Command

| Command | Effect |
| --- | --- |
| `mintlayer-staking status` | Shows whether this node is staking, and if not, why |
| `sudo mintlayer-staking start` | Starts staking now and after every restart, and checks that it works |
| `sudo mintlayer-staking stop` | Stops staking, also after a restart |
| `sudo mintlayer-staking restart` | Restarts the wallet |

There is deliberately no start button in the dashboard: the API has no login, so anybody who can reach it could use such a button.

### What is checked

| State | Meaning |
| --- | --- |
| `staking` | Staking is switched on, and the wallet is connected and in step with the node |
| `not_staking` | The service is not running, or staking is switched off |
| `out_of_sync` | Staking is switched on, but the wallet has lost the node or is behind it, or the node is still syncing |
| `unknown` | The check itself doesn't work |

The wallet's own "Staking" status is not enough: it only says that staking was switched on, and stays that way after the wallet has lost its connection to the node for good.

After five minutes (`ML_STAKING_GRACE`) in the wrong state, `overall_health` becomes `degraded`, or `unknown` if the check doesn't work.

### Pool blocks

With `--pool-check`, the parser asks Mintlayer's public server (`api-server.mintlayer.org`) every 30 minutes how many blocks your pool found. **This sends your pool ID to that server.** The dashboard shows a warning when the pool has found nothing for a time in which it would normally have found 5 to 6 blocks, but at least 24 hours. Because blocks come at random, that also happens by chance now and then (about 0.4% of the time), so this warning never changes `overall_health`.

### Wallet security

- **Wallets with a password** can't be started by the service, because nobody is there to type it. A wallet without a password can be spent by anybody who can read its file, so protect the computer, keep a backup of the wallet and its seed phrase elsewhere, and keep only what you need for staking in it.
- **The wallet's RPC login can spend coins.** Only `mintlayer-staking-check`, running as the wallet's owner, and the `sudo` commands above read it. They make three calls that change nothing: `staking_status`, `wallet_best_block` and `node_chainstate_info`. The parser and the web API get a small file with the result and can't read the login.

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

To monitor staking as well, run `staking.py watch` as the wallet's owner with `ML_STAKING_STATUS_FILE` set to a file it may write, and start the parser with the same setting and `ML_STAKING_MONITOR=on`.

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
| `ML_POOL_ID` | *(empty)* | Your staking pool ID, for the link on the dashboard and the pool check |
| `ML_EXPLORER_URL` | `https://explorer.mintlayer.org` | Explorer used for that link (API) |
| `ML_STAKING_MONITOR` | `off` | Make staking part of the node's health (parser) |
| `ML_STAKING_GRACE` | `300` | Seconds without staking before health is affected (parser) |
| `ML_STAKING_UNIT` | `mintlayer-staking.service` | Service that keeps the staking wallet open |
| `ML_STAKING_ACCOUNT` | `0` | Wallet account to check (staking check). A staking service that already exists is not changed by this. |
| `ML_STAKING_MAX_LAG` | `3` | Blocks the wallet may be behind the node |
| `ML_STAKING_CHECK_INTERVAL` | `30` | Seconds between staking checks |
| `ML_WALLET_RPC_URL` | `http://127.0.0.1:3034` (testnet unit: port `13034`) | Wallet RPC address; must be on this machine (staking check) |
| `ML_WALLET_COOKIE_FILE` | `/run/mintlayer-staking/wallet.cookie` | The wallet's RPC login file (staking check) |
| `ML_STAKING_STATUS_FILE` | `/run/mintlayer-staking-check/status.json` | Where the staking check leaves its result |
| `ML_POOL_CHECK` | `off` | Ask an indexer for the pool's blocks; needs `ML_POOL_ID` (parser) |
| `ML_POOL_CHECK_INTERVAL` | `1800` | Seconds between those requests |
| `ML_POOL_API_URL` | `https://api-server.mintlayer.org/api/v2` | Indexer to ask, for example your own (parser) |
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
bash open_health_port.sh <monitoring-server-IP>
```

The parser itself makes one kind of outgoing request, the GitHub release lookup, and a second one if you turn on the pool check. Set `ML_SKIP_RELEASE_CHECK=1` to turn off the first. It reads the node's peer list through the local RPC. No part of the monitor reads wallet files. The dashboard loads nothing from other sites.
