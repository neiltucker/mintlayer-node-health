import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from dateutil import parser as date_parser

# Configurable via environment variables for multi-operator deployments
LOG_DIR = os.path.expanduser(os.environ.get("ML_LOG_DIR", "~/.mintlayer/mainnet/logs"))
HEALTH_LOG = os.path.join(LOG_DIR, os.environ.get("ML_HEALTH_LOG_NAME", "mintlayer-health.log"))

SYSTEMD_UNIT = os.environ.get("ML_SYSTEMD_UNIT", "mintlayer-node@mainnet.service")
DAEMON_BIN = os.environ.get("ML_DAEMON_BIN", "/usr/bin/mintlayer-node-daemon")
GITHUB_LATEST_RELEASE_URL = os.environ.get(
    "ML_GITHUB_RELEASE_URL",
    "https://api.github.com/repos/mintlayer/mintlayer-core/releases/latest",
)
SKIP_RELEASE_CHECK = os.environ.get("ML_SKIP_RELEASE_CHECK", "").lower() in ("1", "true", "yes")
RELEASE_CACHE_TTL_SECONDS = int(os.environ.get("ML_RELEASE_CACHE_TTL", "3600"))

POLL_INTERVAL = int(os.environ.get("ML_POLL_INTERVAL", "30"))
STALL_THRESHOLD_SECONDS = int(os.environ.get("ML_STALL_THRESHOLD", "600"))
JOURNAL_LINES = int(os.environ.get("ML_JOURNAL_LINES", "4000"))
RECENT_ERROR_WINDOW_LINES = int(os.environ.get("ML_RECENT_ERROR_WINDOW", "300"))
MAX_HEALTH_LOG_LINES = int(os.environ.get("ML_MAX_HEALTH_LOG_LINES", "2000"))
PRUNE_EVERY_N_POLLS = int(os.environ.get("ML_PRUNE_EVERY_N_POLLS", "10"))
PRUNE_PRE_BOOT_HEALTH_ENTRIES = os.environ.get("ML_PRUNE_PRE_BOOT", "true").lower() in ("1", "true", "yes")

_release_cache = {"fetched_at": 0.0, "tag": None}


def ensure_log_dir():
    os.makedirs(LOG_DIR, exist_ok=True)


def normalize_xyz(version_str):
    """Normalize a version string (e.g. 'v1.5.1+3c8020041ea2') to 'x.y.z'."""
    if not version_str or not isinstance(version_str, str):
        return None
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", version_str.strip(), re.I)
    if not m:
        return None
    return f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"


def parse_semver_tuple(version_str):
    xyz = normalize_xyz(version_str)
    if not xyz:
        return None
    return tuple(int(x) for x in xyz.split("."))


def fetch_latest_release_tag():
    """Fetch latest release tag from GitHub API without hardcoding fallbacks."""
    if SKIP_RELEASE_CHECK:
        return None

    now = time.monotonic()
    if _release_cache["fetched_at"] > 0 and (now - _release_cache["fetched_at"]) < RELEASE_CACHE_TTL_SECONDS:
        return _release_cache["tag"]

    req = urllib.request.Request(
        GITHUB_LATEST_RELEASE_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "mintlayer-log-parser",
        },
    )
    tag = None
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
            raw_tag = payload.get("tag_name")
            tag = normalize_xyz(raw_tag) if isinstance(raw_tag, str) else None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        tag = None

    _release_cache["fetched_at"] = now
    _release_cache["tag"] = tag
    return tag


def get_systemd_runtime_info(unit=SYSTEMD_UNIT):
    """Query systemd for active state, MainPID, InvocationID, and start time."""
    info = {
        "active_state": "unknown",
        "main_pid": None,
        "invocation_id": None,
        "start_time": None,
        "start_dt": None,
        "uptime_seconds": None,
    }
    try:
        res = subprocess.run(
            [
                "systemctl",
                "show",
                unit,
                "--property=ActiveState,MainPID,InvocationID,ExecMainStartTimestamp",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        props = {}
        for line in res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()

        info["active_state"] = props.get("ActiveState", "unknown")
        pid_str = props.get("MainPID", "0")
        if pid_str.isdigit() and int(pid_str) > 0:
            info["main_pid"] = int(pid_str)

        inv_id = props.get("InvocationID", "").strip()
        if inv_id and set(inv_id) != {"0"}:
            info["invocation_id"] = inv_id

        start_raw = props.get("ExecMainStartTimestamp", "")
        if start_raw and info["active_state"] == "active":
            dt = date_parser.parse(start_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_utc = dt.astimezone(timezone.utc)
            info["start_dt"] = dt_utc
            info["start_time"] = dt_utc.isoformat()
            info["uptime_seconds"] = max(
                0, int((datetime.now(timezone.utc) - dt_utc).total_seconds())
            )
    except Exception as e:
        print(f"Warning: could not query systemd for {unit}: {e}", flush=True)
    return info


def get_daemon_version():
    """Read normalized x.y.z version from the installed daemon binary."""
    if not os.path.exists(DAEMON_BIN):
        return None, None
    try:
        res = subprocess.run(
            [DAEMON_BIN, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        out = (res.stdout or res.stderr or "").strip()
        if out:
            raw = out.splitlines()[-1].strip()
            return normalize_xyz(raw), raw
    except Exception:
        return None, None
    return None, None


def read_journal_lines(runtime, unit=SYSTEMD_UNIT, lines=JOURNAL_LINES):
    """Read logs scoped to the current node invocation/boot only."""
    cmd = [
        "journalctl",
        "-u",
        unit,
        "-n",
        str(lines),
        "--no-pager",
        "-o",
        "short-iso",
    ]
    if runtime.get("invocation_id"):
        cmd.append(f"_SYSTEMD_INVOCATION_ID={runtime['invocation_id']}")
    else:
        cmd.append("--boot=0")
        if runtime.get("start_dt"):
            cmd.extend(["--since", runtime["start_dt"].isoformat()])

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if res.returncode == 0:
            out_lines = res.stdout.splitlines()
            if out_lines:
                return out_lines
    except Exception as e:
        print(f"Warning: journalctl read failed: {e}", flush=True)

    # Fallback: legacy file logs if present (filtered after start_dt)
    fallback_files = []
    if os.path.isdir(LOG_DIR):
        for name in os.listdir(LOG_DIR):
            if name.startswith(("mintlayer-node-gui.log", "mintlayer-node-daemon.log")):
                p = os.path.join(LOG_DIR, name)
                if os.path.isfile(p):
                    fallback_files.append((p, os.path.getmtime(p)))
    if not fallback_files:
        return []
    latest = max(fallback_files, key=lambda x: x[1])[0]
    with open(latest, "r", encoding="utf-8", errors="ignore") as f:
        raw_lines = f.readlines()[-lines:]

    start_dt = runtime.get("start_dt")
    if not start_dt:
        return raw_lines

    filtered = []
    for line in raw_lines:
        ts = extract_timestamp_from_line(line)
        if ts is None or ts >= start_dt:
            filtered.append(line)
    return filtered


def extract_timestamp_from_line(line):
    """Extract ISO/journald timestamp as UTC datetime."""
    for pattern in (
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))",
        r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4})",
    ):
        m = re.search(pattern, line)
        if m:
            try:
                dt = date_parser.parse(m.group(1))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                pass
    return None


def is_ibd_reckless_warning(low_line):
    return (
        "db reckless mode" in low_line
        or ("reckless mode" in low_line and "ibd" in low_line)
    )


def calculate_network_status(seconds_ago):
    if seconds_ago is None:
        return "unknown"
    if seconds_ago < 300:
        return "optimal"
    if seconds_ago < 600:
        return "normal"
    if seconds_ago < 900:
        return "delayed"
    if seconds_ago < 1800:
        return "degraded"
    return "offline"


def calculate_health_status(data):
    if data["errors"]["panic"] or data["errors"]["db_error"]:
        return "critical"
    if data["service"]["active_state"] != "active":
        return "critical"
    if data["node"]["version"] is None:
        return "unknown"

    network_status = data["node"].get("network")
    if network_status == "offline":
        return "critical"
    if (
        network_status in ("degraded", "delayed")
        or data["chain"]["sync_stalled"]
        or data["peers"]["active_count"] == 0
    ):
        return "degraded"
    return "healthy"


def parse_logs_and_runtime():
    current_time = datetime.now(timezone.utc)
    runtime = get_systemd_runtime_info()
    lines = read_journal_lines(runtime)
    latest_release = fetch_latest_release_tag()

    health_data = {
        "timestamp": current_time.isoformat(),
        "overall_health": "initializing",
        "service": {
            "unit": SYSTEMD_UNIT,
            "active_state": runtime["active_state"],
            "main_pid": runtime["main_pid"],
            "invocation_id": runtime["invocation_id"],
        },
        "node": {
            "version": None,
            "version_build": None,
            "chain": None,
            "network": None,
            "uptime_seconds": runtime["uptime_seconds"],
            "start_time": runtime["start_time"],
        },
        "chain": {
            "best_block": None,
            "last_block_seen_seconds_ago": None,
            "sync_stalled": False,
        },
        "peers": {
            "active_count": 0,
            "peers_estimate": 0,
            "dial_failures_in_window": 0,
            "ipv6_dial_failures_in_window": 0,
            "user_agents": {},
        },
        "errors": {
            "db_error": False,
            "panic": False,
            "ibd_reckless_mode_warning": False,
            "recent_error_count": 0,
            "recent_warn_count": 0,
        },
    }

    active_peers = {}
    latest_new_tip_time = None
    latest_new_tip_height = None
    latest_activity_time = None
    dial_failures = 0
    ipv6_dial_failures = 0

    parsed_lines = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        ts = extract_timestamp_from_line(line)
        parsed_lines.append((line, low, ts))

        ver_match = re.search(r'version="([^"]+)"', line)
        if ver_match:
            raw_ver = ver_match.group(1)
            health_data["node"]["version_build"] = raw_ver
            xyz = normalize_xyz(raw_ver)
            if xyz:
                health_data["node"]["version"] = xyz

        chain_match = re.search(r'chain="([^"]+)"', line)
        if chain_match:
            health_data["node"]["chain"] = chain_match.group(1)

        peer_accepted = re.search(r"new peer accepted,\s*peer_id:\s*(\d+)", line, re.I)
        if peer_accepted:
            pid = peer_accepted.group(1)
            ua_match = re.search(r"user agent:\s*([^\r\n]+)", line, re.I)
            active_peers[pid] = ua_match.group(1).strip() if ua_match else "unknown"
            if ts:
                latest_activity_time = ts

        for pat in (
            r"peer disconnected,\s*peer_id:\s*(\d+)",
            r"dead peer detected:\s*(\d+)",
            r"peer_id:\s*(\d+).*(?:disconnect|closed|removed)",
        ):
            m = re.search(pat, line, re.I)
            if m:
                active_peers.pop(m.group(1), None)

        if "failed to dial peer" in low or ("outbound connection to" in low and "failed" in low):
            dial_failures += 1
            if "[" in line and "]:" in line:
                ipv6_dial_failures += 1

        tip_match = re.search(r"new tip.*height\s+(\d+)", line, re.I)
        if tip_match and ts:
            latest_new_tip_height = int(tip_match.group(1))
            latest_new_tip_time = ts
            latest_activity_time = ts
        elif ts and ("process_block" in low or "p2p::peer_manager" in low):
            if latest_activity_time is None or ts > latest_activity_time:
                latest_activity_time = ts

        if is_ibd_reckless_warning(low):
            health_data["errors"]["ibd_reckless_mode_warning"] = True

    recent_slice = parsed_lines[-RECENT_ERROR_WINDOW_LINES:]
    db_error_recent = False
    panic_recent = False
    recent_error_count = 0
    recent_warn_count = 0

    for _line, low, _ts in recent_slice:
        if is_ibd_reckless_warning(low):
            recent_warn_count += 1
            continue

        is_err = bool(re.search(r"\b(error|err)\b", low))
        is_warn = bool(re.search(r"\b(warn|warning)\b", low))

        has_panic = bool(
            "panicked at" in low
            or "panic::" in low
            or re.search(r"\bthread '.*' panicked\b", low)
        )
        has_real_db_err = bool(
            re.search(
                r"\b(database error|db error|db_error|corruption detected|failed to open db|db corrupted)\b",
                low,
            )
            and not re.search(r"\b(no|without|zero)\s+(db\s+|database\s+)?corrupt", low)
        )

        if has_panic:
            panic_recent = True
            recent_error_count += 1
        if has_real_db_err:
            db_error_recent = True
            recent_error_count += 1
        elif is_err and "failed to dial peer" not in low:
            recent_error_count += 1
        elif is_warn:
            recent_warn_count += 1

    health_data["errors"]["db_error"] = db_error_recent
    health_data["errors"]["panic"] = panic_recent
    health_data["errors"]["recent_error_count"] = recent_error_count
    health_data["errors"]["recent_warn_count"] = recent_warn_count

    if health_data["node"]["version"] is None:
        xyz, raw_ver = get_daemon_version()
        health_data["node"]["version"] = xyz
        if raw_ver and health_data["node"]["version_build"] is None:
            health_data["node"]["version_build"] = raw_ver

    ua_counts = {}
    for ua in active_peers.values():
        ua_counts[ua] = ua_counts.get(ua, 0) + 1

    health_data["peers"]["active_count"] = len(active_peers)
    health_data["peers"]["peers_estimate"] = len(active_peers)
    health_data["peers"]["dial_failures_in_window"] = dial_failures
    health_data["peers"]["ipv6_dial_failures_in_window"] = ipv6_dial_failures
    health_data["peers"]["user_agents"] = ua_counts

    health_data["chain"]["best_block"] = latest_new_tip_height
    if latest_new_tip_time:
        age = max(0, int((current_time - latest_new_tip_time).total_seconds()))
        health_data["chain"]["last_block_seen_seconds_ago"] = age
        health_data["chain"]["sync_stalled"] = age > STALL_THRESHOLD_SECONDS

    ref_time = latest_new_tip_time or latest_activity_time
    if ref_time:
        age = max(0, int((current_time - ref_time).total_seconds()))
        health_data["node"]["network"] = calculate_network_status(age)
    elif runtime["active_state"] == "active":
        health_data["node"]["network"] = "normal"

    cur_ver = health_data["node"]["version"]
    cur_tuple = parse_semver_tuple(cur_ver)
    lat_tuple = parse_semver_tuple(latest_release)
    versions = {}
    if cur_ver is not None:
        versions["current"] = cur_ver
    if latest_release is not None:
        versions["latest_release"] = latest_release
    if cur_tuple is not None and lat_tuple is not None:
        versions["up_to_date"] = cur_tuple >= lat_tuple
        versions["behind_release"] = cur_tuple < lat_tuple
    if versions:
        health_data["versions"] = versions

    health_data["overall_health"] = calculate_health_status(health_data)
    return health_data, runtime.get("start_dt")


def prune_health_log(start_dt, force=False):
    """Drop pre-boot entries and cap total lines periodically to reduce disk I/O."""
    if not os.path.exists(HEALTH_LOG):
        return
    try:
        with open(HEALTH_LOG, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.read().splitlines()
    except Exception:
        return

    if not force and len(lines) <= MAX_HEALTH_LOG_LINES and not PRUNE_PRE_BOOT_HEALTH_ENTRIES:
        return

    kept = []
    changed = False
    for line in lines:
        s = line.strip()
        if not s:
            changed = True
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            changed = True
            continue

        if PRUNE_PRE_BOOT_HEALTH_ENTRIES and start_dt is not None:
            ts_raw = obj.get("timestamp")
            if ts_raw:
                try:
                    ts = date_parser.parse(ts_raw)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts.astimezone(timezone.utc) < start_dt:
                        changed = True
                        continue
                except Exception:
                    pass
        kept.append(json.dumps(obj, separators=(",", ":")))

    if len(kept) > MAX_HEALTH_LOG_LINES:
        kept = kept[-MAX_HEALTH_LOG_LINES:]
        changed = True

    if not changed and not force:
        return

    tmp_path = HEALTH_LOG + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        for item in kept:
            f.write(item + "\n")
    os.replace(tmp_path, HEALTH_LOG)


def write_health_log(data, start_dt, poll_count):
    ensure_log_dir()
    if poll_count == 1 or (PRUNE_EVERY_N_POLLS > 0 and poll_count % PRUNE_EVERY_N_POLLS == 0):
        prune_health_log(start_dt, force=(poll_count == 1))

    with open(HEALTH_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(data, separators=(",", ":")) + "\n")

    uptime = data["node"]["uptime_seconds"]
    uptime_str = str(timedelta(seconds=uptime)) if uptime is not None else "N/A"
    ver = data["node"].get("version") or "unknown"
    latest = data.get("versions", {}).get("latest_release")
    ver_str = f"{ver} (latest: {latest})" if latest else ver
    print(
        f"[{data['timestamp']}] Health: {data['overall_health']} | "
        f"Service: {data['service']['active_state']} | "
        f"Peers: {data['peers']['active_count']} | "
        f"Version: {ver_str} | "
        f"Uptime: {uptime_str}",
        flush=True,
    )


def main():
    ensure_log_dir()
    print(f"Monitoring {SYSTEMD_UNIT} every {POLL_INTERVAL}s -> {HEALTH_LOG}", flush=True)
    poll_count = 0
    while True:
        try:
            poll_count += 1
            data, start_dt = parse_logs_and_runtime()
            write_health_log(data, start_dt, poll_count)
            time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            print("\nShutting down...", flush=True)
            break
        except Exception as e:
            print(f"Unexpected error: {e}", flush=True)
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
