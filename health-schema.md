# Node Health Schema

## Overview

This document defines the health data that `log_parser.py` writes and `health_api.py` serves (API version 0.10.0).

**Design goals**
- Read-only: nothing on the node is changed
- Safe for node operators to expose to dashboards, explorers and monitoring systems
- Derived from systemd state and node logs, plus the node's peer list from its local RPC when available
- Optionally includes whether the node is staking (`staking`) and whether its pool finds blocks (`pool`)
- Pollable every 30 seconds

Each snapshot is one line of JSON in `mintlayer-health.log`. `/health` returns the latest snapshot plus `meta`.

## Example `/health` response

```json
{
  "timestamp": "2026-12-22T19:30:00.123456+00:00",
  "overall_health": "healthy",
  "meta": {
    "log_age_seconds": 4,
    "is_stale": false,
    "last_reported_health": "healthy"
  },
  "service": {
    "unit": "mintlayer-node@mainnet.service",
    "active_state": "active",
    "main_pid": 1234,
    "invocation_id": "0123456789abcdef0123456789abcdef",
    "log_source": "journald"
  },
  "node": {
    "version": "1.5.1",
    "chain": "mainnet",
    "network": "optimal",
    "uptime_seconds": 86400,
    "start_time": "2026-12-21T19:30:00+00:00"
  },
  "chain": {
    "best_block": 100000,
    "best_block_time": "2026-12-22T19:28:55+00:00",
    "last_block_seen_seconds_ago": 60,
    "syncing": false,
    "sync_stalled": false
  },
  "peers": {
    "active_count": 8,
    "peers_estimate": 8,
    "outbound_count": 8,
    "inbound_count": null,
    "source": "log",
    "scope": "outbound",
    "count_complete": true,
    "rpc_status": "off",
    "rpc_error": null,
    "dial_failures_in_window": 3,
    "ipv6_dial_failures_in_window": 0,
    "user_agents": { "MintlayerCore v1.5.1": 8 }
  },
  "errors": {
    "db_error": false,
    "panic": false,
    "ibd_reckless_mode_warning": false,
    "recent_error_count": 0,
    "recent_warn_count": 1
  },
  "versions": {
    "current": "1.5.1",
    "latest_release": "1.5.1",
    "up_to_date": true,
    "behind_release": false
  }
}
```

Values are illustrative.

## overall_health

The first matching row applies.

| Value | Meaning |
| --- | --- |
| `stale` | `/health` and `/status` only: the parser has stopped writing snapshots. The last verdict is in `meta.last_reported_health`. |
| `critical` | A panic or database error was logged within the error window, the service is known not to be active, or `node.network` is `offline` |
| `unknown` | systemd could not be queried, no node logs could be read, or the node version could not be determined |
| `degraded` | `chain.sync_stalled` is true, or `node.network` is `degraded` |
| `syncing` | The node is catching up with the chain |
| `initializing` | The node is running but no new block has been seen yet |
| `degraded` | `peers.active_count` is 0 |
| `degraded` | `staking.problem` is true and `staking.state` is `not_staking` or `out_of_sync` |
| `unknown` | `staking.problem` is true and `staking.state` is `unknown` |
| `healthy` | None of the above |

`/status` can also return `unavailable` when there is no snapshot to read.

## meta

Added by the API; not part of the stored snapshot. `/health/raw` returns it as `_meta`, without `last_reported_health`.

| Field | Type | Description |
| --- | --- | --- |
| `log_age_seconds` | number | Seconds since the parser last wrote to the health log |
| `is_stale` | boolean | True if the age exceeds `ML_STALE_AFTER_SECONDS` |
| `last_reported_health` | string | `overall_health` as the parser wrote it |

## service

| Field | Type | Description |
| --- | --- | --- |
| `unit` | string | systemd unit being monitored |
| `active_state` | string | systemd `ActiveState`, or `unknown` |
| `main_pid` | number \| null | Main process id |
| `invocation_id` | string \| null | systemd invocation id of the current run |
| `log_source` | `journald` \| `file` \| null | Where logs were read from; null if none could be read |

## node

| Field | Type | Description |
| --- | --- | --- |
| `version` | string \| null | Node version as `x.y.z` |
| `version_build` | string \| null | Version with build details (`/health/raw` and history only) |
| `chain` | string \| null | `mainnet`, `testnet`, ... |
| `network` | string | Recent network activity, see below |
| `uptime_seconds` | number \| null | Seconds since the service started |
| `start_time` | string \| null | Service start time (ISO-8601 UTC) |

`node.network` depends on the time since the last new block, or since other peer activity if no block has been seen:

| Time | State |
| --- | --- |
| under 5 minutes | `optimal` |
| 5 to 10 minutes | `normal` |
| 10 to 15 minutes | `delayed` (information only, does not change `overall_health`) |
| 15 to 30 minutes | `degraded` |
| 30 minutes or more | `offline` |
| not available | `unknown` |

## chain

| Field | Type | Description |
| --- | --- | --- |
| `best_block` | number \| null | Height of the latest block seen in the log |
| `best_block_time` | string \| null | That block's own timestamp |
| `last_block_seen_seconds_ago` | number \| null | Seconds since the node accepted it |
| `syncing` | boolean \| null | True if the latest block was already more than 30 minutes old when the node accepted it (`ML_SYNC_LAG_THRESHOLD`) |
| `sync_stalled` | boolean | True if no block has been accepted for 15 minutes (`ML_STALL_THRESHOLD`) |

## peers

| Field | Type | Description |
| --- | --- | --- |
| `active_count` | number \| null | Open peers within `scope`; null if unknown |
| `peers_estimate` | number \| null | Same value, kept for existing consumers |
| `outbound_count` | number \| null | Open outbound peers |
| `inbound_count` | number \| null | Open inbound peers; null if RPC is not used |
| `source` | `log` \| `rpc` | Where the peer list came from |
| `scope` | `outbound` \| `all` | `outbound` with logs, because the node logs inbound peers at debug level only; `all` with RPC |
| `count_complete` | boolean | False if older log entries are missing, in which case the count is a minimum |
| `rpc_status` | `off` \| `ok` \| `unavailable` \| `error` | State of the RPC lookup. `unavailable`: no login was found or it may not be read. `error`: the lookup failed. The logs are used in all cases but `ok`. |
| `rpc_error` | string \| null | Reason, if `unavailable` or `error` |
| `dial_failures_in_window` | number | Failed outbound connections in the lines read |
| `ipv6_dial_failures_in_window` | number | The IPv6 part of those |
| `user_agents` | object | Number of counted peers per user agent |

## errors

The flags and counts cover the last hour (`ML_ERROR_WINDOW_SECONDS`), as far as the lines read (`ML_JOURNAL_LINES`) go back.

| Field | Type | Description |
| --- | --- | --- |
| `db_error` | boolean | A database error was logged |
| `panic` | boolean | A panic was logged |
| `ibd_reckless_mode_warning` | boolean | The node logged its reckless-mode notice. Informational; covers all lines read. |
| `recent_error_count` | number | Error lines |
| `recent_warn_count` | number | Warning lines |

## versions

Left out when nothing is known. `latest_release`, `up_to_date` and `behind_release` are missing if the release lookup is disabled or has not succeeded.

| Field | Type | Description |
| --- | --- | --- |
| `current` | string | Same as `node.version` |
| `latest_release` | string | Latest Mintlayer Core release on GitHub |
| `up_to_date` | boolean | `current` is at least `latest_release` |
| `behind_release` | boolean | `current` is older than `latest_release` |

## staking

Present only if staking monitoring is on (`ML_STAKING_MONITOR`).

```json
"staking": {
  "state": "not_staking",
  "reason": "service_not_running",
  "problem": true,
  "not_staking_seconds": 5400,
  "service_state": "inactive",
  "wallet_height": null,
  "node_height": null,
  "checked_at": null
}
```

| Field | Type | Description |
| --- | --- | --- |
| `state` | `staking` \| `not_staking` \| `out_of_sync` \| `unknown` | Whether this node is staking |
| `reason` | string | Why, see below |
| `problem` | boolean | True once the state has not been `staking` for longer than the grace period (`ML_STAKING_GRACE`). Only then is `overall_health` affected. |
| `not_staking_seconds` | number \| null | How long the state has not been `staking`, as far as the parser has seen; null while staking |
| `service_state` | string | systemd `ActiveState` of the staking service, `missing` or `unknown` |
| `wallet_height`, `node_height` | number \| null | Latest block of the wallet, and of the node as the wallet sees it |
| `checked_at` | string \| null | When the wallet was last asked |

| `state` | `reason` | Meaning |
| --- | --- | --- |
| `staking` | `ok` | Staking is on; the wallet is connected and in step with the node |
| `not_staking` | `service_missing` | The staking service is not installed |
| `not_staking` | `service_not_running` | The staking service is not running |
| `not_staking` | `staking_off` | The wallet is open, but staking is not switched on |
| `out_of_sync` | `wallet_disconnected` | The wallet has lost the node and needs a restart |
| `out_of_sync` | `wallet_behind` | The wallet is more than `ML_STAKING_MAX_LAG` blocks behind the node |
| `out_of_sync` | `node_syncing` | The node is still syncing |
| `unknown` | `wallet_not_answering` | The service is running, but its wallet doesn't answer |
| `unknown` | `login_failed` | The check could not log in to the wallet |
| `unknown` | `no_recent_check` | There is no recent result from the staking check |
| `unknown` | `service_state_unknown` | systemd could not be queried |

`staking` means that the node is trying to produce blocks. How often it succeeds depends on the pool's stake and on chance.

## pool

Present only if the pool check is on (`ML_POOL_CHECK`). It never affects `overall_health`.

| Field | Type | Description |
| --- | --- | --- |
| `state` | `active` \| `quiet` \| `unknown` | `quiet` if no block was found in the last `recent_hours` |
| `error` | string \| null | Why the state is `unknown` |
| `blocks_30d` | number \| null | Blocks found in 30 days (refreshed every 6 hours) |
| `recent_blocks` | number \| null | Blocks found in the last `recent_hours` |
| `recent_hours` | number \| null | Time in which the pool would find 5.5 blocks on average, between 24 hours and 30 days |
| `checked_at` | string \| null | When the indexer last gave an answer |

## links

Present only if `ML_POOL_ID` is set. `pool` is the address of that pool on the explorer.

## /peers

| Field | Type | Description |
| --- | --- | --- |
| `timestamp`, `age_seconds`, `is_stale` | | When the list was made and whether it is too old to trust |
| `source`, `scope`, `rpc_status`, `rpc_error` | | As in `peers` above |
| `complete` | boolean | False if older log entries are missing |
| `addresses_masked` | boolean | True unless `ML_SHOW_PEER_IPS` is on. Masked addresses look like `203.0.x.x`. |
| `connected` | array | Open peers |
| `recent` | array | Addresses that are not connected now but had a connection closed or failed in the last 24 hours (at most 100, newest first) |

Each item in `connected`:

| Field | Type | Description |
| --- | --- | --- |
| `peer_id` | string | The node's id for the connection |
| `address` | string \| null | IP address and port |
| `direction` | `outbound` \| `inbound` | Who opened the connection |
| `role` | string \| null | The node's peer role, such as `OutboundFullRelay` |
| `software` | string \| null | Node software name, as claimed by the peer |
| `version` | string \| null | Node version, such as `1.5.1`, as claimed by the peer |
| `connected_since` | string \| null | From the log; normally null for inbound peers |
| `ping_ms`, `ping_wait_ms` | number \| null | Last ping, and time spent waiting for a reply now (RPC only) |
| `ban_score` | number \| null | The node's misbehaviour score for the peer (RPC only) |
| `last_block_time` | string \| null | When the peer last sent a block that became the tip (RPC only) |

Each item in `recent`:

| Field | Type | Description |
| --- | --- | --- |
| `address`, `direction`, `role` | | As above, for the latest event |
| `software`, `version` | string \| null | From when the peer was last connected; null if it never connected |
| `status` | `closed` \| `failed` | An open connection ended, or a connection was never completed |
| `time` | string | Time of the latest event |
| `reason` | string \| null | Reason given in the log |
| `initiated_by` | `local` \| `remote` \| null | Who ended it |
| `count` | number | Events for this address seen in the period |

## /health/hourly

`hours` is a list with one item per hour, oldest first: `hour` (start, UTC), `health` (the worst state seen in that hour, null without data) and `checks` (number of snapshots per state). The current hour can be up to 5 minutes behind.

## Compatibility

- Fields may be added, changed or removed between API versions. Check the API version at `/`.
- Consumers should ignore unknown fields and tolerate missing or null ones.

**Changes in 0.10.0**
- Added the optional `staking` and `pool`. With staking monitoring on, `overall_health` can be `degraded` or `unknown` because of `staking`.
- `/debug/last-entries` includes the staking state.

**Changes in 0.9.1**
- `ipv6_dial_failures_in_window` was wrong before: it counted every failure as IPv6.

**Changes in 0.9.0**
- The RPC lookup is automatic. `rpc_status` can be `unavailable`.
- `overall_health` is `unknown`, not `critical`, if systemd can't be queried.

**Changes in 0.8.0**
- Added `/peers`, `/health/hourly` and `links`.
- Added `outbound_count`, `inbound_count`, `source`, `rpc_status` and `rpc_error` to `peers`. `scope` can now be `all`.

**Changes in 0.7.0**
- `consensus.fork_compatible` was removed. Use `versions` to see whether a node is behind the latest release.
- `overall_health` can be `syncing` or `stale`.
- `peers.active_count` and `peers.peers_estimate` can be null.
- Added `service.log_source`, `chain.best_block_time`, `chain.syncing`, `peers.scope`, `peers.count_complete` and `meta.last_reported_health`.

## Out of scope

- Wallet data and balances
- Write or RPC actions, such as starting to stake (see the `mintlayer-staking` command in the README)
