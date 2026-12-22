import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections import deque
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
STALL_THRESHOLD_SECONDS = int(os.environ.get("ML_STALL_THRESHOLD", "900"))
SYNC_LAG_THRESHOLD_SECONDS = int(os.environ.get("ML_SYNC_LAG_THRESHOLD", "1800"))
JOURNAL_LINES = int(os.environ.get("ML_JOURNAL_LINES", "4000"))
ERROR_WINDOW_SECONDS = int(os.environ.get("ML_ERROR_WINDOW_SECONDS", "3600"))
MAX_HEALTH_LOG_LINES = int(os.environ.get("ML_MAX_HEALTH_LOG_LINES", "2000"))
PRUNE_EVERY_N_POLLS = int(os.environ.get("ML_PRUNE_EVERY_N_POLLS", "10"))
PRUNE_PRE_BOOT_HEALTH_ENTRIES = os.environ.get("ML_PRUNE_PRE_BOOT", "false").lower() in ("1", "true", "yes")

# After a failed GitHub lookup, retry sooner than the normal cache TTL.
RELEASE_RETRY_SECONDS = 300
# Peer scans overlap the previous scan slightly so that no event is missed.
PEER_SCAN_OVERLAP_SECONDS = 15
PEER_SCAN_TIMEOUT_SECONDS = 60
# After a failed scan (e.g. a huge journal on a slow disk) wait before trying again.
PEER_SCAN_RETRY_SECONDS = 600

_release_cache = {"next_fetch_at": None, "tag": None}

# journalctl --grep pattern for the events needed to count peers. The startup line
# tells us whether the journal still holds the whole history of this invocation.
PEER_EVENT_GREP = (
    "Starting mintlayer-core version|New peer accepted|Connection closed, peer_id"
    "|Peer disconnected, peer_id|dead peer detected"
)

LEVEL_RE = re.compile(r"\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+(TRACE|DEBUG|INFO|WARN|ERROR)\b")
PEER_ACCEPTED_RE = re.compile(r"new peer accepted,\s*peer_id:\s*(\d+)", re.I)
PEER_ROLE_RE = re.compile(r"\brole:\s*(\w+)", re.I)
PEER_USER_AGENT_RE = re.compile(r"user agent:\s*([^\r\n]+)", re.I)
PEER_CLOSED_RES = (
    # Mintlayer Core v1.5.1, logged at info for outbound connections
    re.compile(r"connection closed,\s*peer_id:\s*(\d+)", re.I),
    # Older versions, and v1.5.1 at debug
    re.compile(r"peer disconnected,\s*peer_id:\s*(\d+)", re.I),
    re.compile(r"dead peer detected:\s*(\d+)", re.I),
)
NEW_TIP_RE = re.compile(r"new tip in chainstate.*?height\s+(\d+)(?:,\s*timestamp:\s*(\d+))?", re.I)
PANIC_RE = re.compile(r"panicked at|\bpanic in thread '", re.I)
DB_ERROR_RE = re.compile(
    r"\b(?:"
    r"database error|db error|db_error|databasefailure|database internal error"
    r"|database has been corrupted|corruption detected|db corrupted"
    r"|out of storage space|fatal storage error|fatal i/o error"
    r"|failed to open db|failed to commit to the db"
    r"|db failure (?:when|during)"
    r")\b",
    re.I,
)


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
    if _release_cache["next_fetch_at"] is not None and now < _release_cache["next_fetch_at"]:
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

    if tag is None:
        # Keep the last known release and try again soon.
        _release_cache["next_fetch_at"] = now + min(RELEASE_RETRY_SECONDS, RELEASE_CACHE_TTL_SECONDS)
    else:
        _release_cache["tag"] = tag
        _release_cache["next_fetch_at"] = now + RELEASE_CACHE_TTL_SECONDS
    return _release_cache["tag"]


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
            # Force UTC so the timestamp never carries an ambiguous zone name.
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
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


def journal_scope_args(runtime):
    """journalctl arguments that limit output to the current node invocation."""
    if runtime.get("invocation_id"):
        return [f"_SYSTEMD_INVOCATION_ID={runtime['invocation_id']}"]
    args = ["--boot=0"]
    if runtime.get("start_dt"):
        args.append(f"--since=@{int(runtime['start_dt'].timestamp())}")
    return args


def run_journalctl(args, timeout):
    """Run journalctl. Returns (lines, error); error is None on success."""
    try:
        res = subprocess.run(
            ["journalctl", "--no-pager", "-o", "short-iso", *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return [], str(e)

    # Drop journalctl's own notes, such as "-- No entries --"
    lines = [x for x in res.stdout.splitlines() if x.strip() and not x.startswith("-- ")]
    stderr = res.stderr.strip()
    # With --grep, "nothing matched" also gives a non-zero exit code, but no message.
    if res.returncode != 0 and stderr:
        return lines, stderr.splitlines()[-1]
    if not lines and ("permission" in stderr.lower() or "not seeing messages" in stderr.lower()):
        return lines, "no permission to read the journal (see the README)"
    return lines, None


def read_fallback_log_lines(runtime, lines):
    """Read the node's own log file, if any (used when journald has nothing)."""
    fallback_files = []
    if os.path.isdir(LOG_DIR):
        for name in os.listdir(LOG_DIR):
            if name.startswith(("mintlayer-node-gui.log", "mintlayer-node-daemon.log")):
                p = os.path.join(LOG_DIR, name)
                if os.path.isfile(p) and not name.endswith(".gz"):
                    fallback_files.append((p, os.path.getmtime(p)))
    if not fallback_files:
        return []
    latest = max(fallback_files, key=lambda x: x[1])[0]
    with open(latest, "r", encoding="utf-8", errors="ignore") as f:
        raw_lines = list(deque(f, maxlen=lines))

    start_dt = runtime.get("start_dt")
    if not start_dt:
        return raw_lines

    filtered = []
    for line in raw_lines:
        ts = extract_timestamp_from_line(line)
        if ts is None or ts >= start_dt:
            filtered.append(line)
    return filtered


def read_journal_lines(runtime, unit=SYSTEMD_UNIT, lines=JOURNAL_LINES):
    """Read recent logs of the current invocation. Returns (lines, source)."""
    out_lines, error = run_journalctl(
        ["-u", unit, "-n", str(lines), *journal_scope_args(runtime)], timeout=10
    )
    if error:
        print(f"Warning: journalctl read failed: {error}", flush=True)
    if out_lines:
        return out_lines, "journald"

    file_lines = read_fallback_log_lines(runtime, lines)
    return file_lines, ("file" if file_lines else None)


class PeerTracker:
    """Counts open outbound peers over the whole node invocation.

    The first poll scans all peer events of the invocation; later polls only read
    new ones. Peer ids are never reused within a run of the node, so reading an
    event twice is harmless.

    Inbound peers are not counted: the node logs them at debug level only. Feeler
    connections are short-lived probes and are not counted either.
    """

    def __init__(self):
        self.reset(None)

    def reset(self, key):
        self.key = key
        self.peers = {}
        self.last_scan = None
        self.next_try = 0.0
        self.saw_any_event = False
        self.saw_start = False

    def apply(self, lines):
        for raw_line in lines:
            line = flatten_json_line(raw_line)
            if "Starting mintlayer-core version" in line:
                # A new process: peers of an earlier one are gone.
                self.peers.clear()
                self.saw_start = True
                continue
            m = PEER_ACCEPTED_RE.search(line)
            if m:
                self.saw_any_event = True
                role = PEER_ROLE_RE.search(line)
                if role and role.group(1).lower() in ("inbound", "feeler"):
                    continue
                ua = PEER_USER_AGENT_RE.search(line)
                self.peers[m.group(1)] = ua.group(1).strip() if ua else "unknown"
                continue
            for pattern in PEER_CLOSED_RES:
                m = pattern.search(line)
                if m:
                    self.saw_any_event = True
                    self.peers.pop(m.group(1), None)
                    break

    def update(self, runtime, window_lines, source, unit=SYSTEMD_UNIT):
        if source != "journald":
            # Log file or nothing: only the lines at hand are available.
            self.reset(None)
            self.apply(window_lines)
            return

        key = (runtime.get("invocation_id"), runtime.get("start_time"))
        if key != self.key:
            self.reset(key)

        scan_started = time.time()
        if time.monotonic() < self.next_try:
            self.apply(self._skip_known_start(window_lines))
            return
        # journalctl uses the last --since it is given, so the one for an incremental
        # scan must come after the scope arguments.
        args = ["-u", unit, f"--grep={PEER_EVENT_GREP}", *journal_scope_args(runtime)]
        if self.last_scan is not None:
            args.append(f"--since=@{int(self.last_scan - PEER_SCAN_OVERLAP_SECONDS)}")
        lines, error = run_journalctl(args, timeout=PEER_SCAN_TIMEOUT_SECONDS)
        if error:
            print(f"Warning: peer scan failed, using recent lines only: {error}", flush=True)
            self.next_try = time.monotonic() + PEER_SCAN_RETRY_SECONDS
            self.apply(self._skip_known_start(window_lines))
            return
        self.apply(self._skip_known_start(lines))
        self.last_scan = scan_started

    def _skip_known_start(self, lines):
        """Ignore a startup line that an earlier scan of this invocation already handled."""
        if not self.saw_start:
            return lines
        return [x for x in lines if "Starting mintlayer-core version" not in x]

    def result(self):
        """Returns (count, complete, user_agents); count is None when unknown."""
        if not self.saw_start and not self.saw_any_event:
            return None, False, {}
        if not self.saw_start and not self.peers:
            # Older events were dropped from the log, so zero can't be trusted.
            return None, False, {}
        user_agents = {}
        for ua in self.peers.values():
            user_agents[ua] = user_agents.get(ua, 0) + 1
        return len(self.peers), self.saw_start, user_agents


_peer_tracker = PeerTracker()


def flatten_json_line(line):
    """Rewrite a JSON log line (node option --log-format json) in the text layout."""
    pos = line.find('{"')
    if pos < 0:
        return line
    try:
        event = json.loads(line[pos:])
        message = event["fields"]["message"]
    except (ValueError, KeyError, TypeError):
        return line
    node = {}
    for span in event.get("spans") or []:
        if isinstance(span, dict) and span.get("name") == "node":
            node = span
    return (
        f'{line[:pos]}{event.get("timestamp", "")} {event.get("level", "")} '
        f'node{{version="{node.get("version", "")}" chain="{node.get("chain", "")}"}}: '
        f'{event.get("target", "")}: {message}'
    )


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
    if data["service"]["log_source"] is None or data["node"]["version"] is None:
        return "unknown"

    network_status = data["node"]["network"]
    if network_status == "offline":
        return "critical"
    if data["chain"]["sync_stalled"] or network_status == "degraded":
        return "degraded"
    if data["chain"]["syncing"]:
        return "syncing"
    if data["chain"]["best_block"] is None:
        return "initializing"
    if data["peers"]["active_count"] == 0:
        return "degraded"
    return "healthy"


def parse_logs_and_runtime():
    current_time = datetime.now(timezone.utc)
    runtime = get_systemd_runtime_info()
    lines, log_source = read_journal_lines(runtime)
    _peer_tracker.update(runtime, lines, log_source)
    latest_release = fetch_latest_release_tag()

    health_data = {
        "timestamp": current_time.isoformat(),
        "overall_health": "initializing",
        "service": {
            "unit": SYSTEMD_UNIT,
            "active_state": runtime["active_state"],
            "main_pid": runtime["main_pid"],
            "invocation_id": runtime["invocation_id"],
            "log_source": log_source,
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
            "best_block_time": None,
            "last_block_seen_seconds_ago": None,
            "syncing": None,
            "sync_stalled": False,
        },
        "peers": {
            "active_count": None,
            "peers_estimate": None,
            "scope": "outbound",
            "count_complete": False,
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

    latest_new_tip_time = None
    latest_new_tip_height = None
    latest_new_tip_block_time = None
    latest_activity_time = None
    dial_failures = 0
    ipv6_dial_failures = 0

    parsed_lines = []
    for raw_line in lines:
        line = flatten_json_line(raw_line.strip())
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

        if ts and PEER_ACCEPTED_RE.search(line):
            latest_activity_time = ts

        if "failed to dial peer" in low or ("outbound connection to" in low and "failed" in low):
            dial_failures += 1
            if "[" in line and "]:" in line:
                ipv6_dial_failures += 1

        tip_match = NEW_TIP_RE.search(line)
        if tip_match and ts:
            latest_new_tip_height = int(tip_match.group(1))
            latest_new_tip_time = ts
            block_time = tip_match.group(2)
            latest_new_tip_block_time = int(block_time) if block_time else None
            latest_activity_time = ts
        elif ts and ("process_block" in low or "p2p::peer_manager" in low):
            if latest_activity_time is None or ts > latest_activity_time:
                latest_activity_time = ts

        if is_ibd_reckless_warning(low):
            health_data["errors"]["ibd_reckless_mode_warning"] = True

    db_error_recent = False
    panic_recent = False
    recent_error_count = 0
    recent_warn_count = 0
    error_cutoff = current_time - timedelta(seconds=ERROR_WINDOW_SECONDS)
    line_time = None

    for line, low, ts in parsed_lines:
        # Lines without a timestamp belong to the line before them.
        line_time = ts or line_time
        if line_time is not None and line_time < error_cutoff:
            continue
        if is_ibd_reckless_warning(low):
            recent_warn_count += 1
            continue

        level_match = LEVEL_RE.search(line)
        level = level_match.group(1) if level_match else None
        if level in ("TRACE", "DEBUG", "INFO"):
            # Routine lines may quote peer-supplied text, so never raise flags on them.
            continue

        if PANIC_RE.search(line):
            panic_recent = True
            recent_error_count += 1
        elif DB_ERROR_RE.search(line):
            db_error_recent = True
            recent_error_count += 1
        elif level == "ERROR" or (level is None and re.search(r"\berror\b", low)):
            recent_error_count += 1
        elif level == "WARN" or (level is None and re.search(r"\bwarn(?:ing)?\b", low)):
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

    if runtime["active_state"] == "active":
        peer_count, peers_complete, ua_counts = _peer_tracker.result()
    else:
        # A stopped node has no peers, whatever the log says.
        peer_count, peers_complete, ua_counts = 0, True, {}
    health_data["peers"]["active_count"] = peer_count
    health_data["peers"]["peers_estimate"] = peer_count
    health_data["peers"]["count_complete"] = peers_complete
    health_data["peers"]["dial_failures_in_window"] = dial_failures
    health_data["peers"]["ipv6_dial_failures_in_window"] = ipv6_dial_failures
    health_data["peers"]["user_agents"] = ua_counts

    chain = health_data["chain"]
    chain["best_block"] = latest_new_tip_height
    if latest_new_tip_time:
        age = max(0, int((current_time - latest_new_tip_time).total_seconds()))
        chain["last_block_seen_seconds_ago"] = age
        chain["sync_stalled"] = age > STALL_THRESHOLD_SECONDS
        if latest_new_tip_block_time is not None:
            block_dt = datetime.fromtimestamp(latest_new_tip_block_time, timezone.utc)
            chain["best_block_time"] = block_dt.isoformat()
            # How old the block already was when the node accepted it: small for a
            # node that follows the chain, large for one that is catching up.
            lag = (latest_new_tip_time - block_dt).total_seconds()
            chain["syncing"] = lag > SYNC_LAG_THRESHOLD_SECONDS
    elif log_source and runtime["active_state"] == "active":
        # No block in the lines we read. That is a stall if they cover enough time.
        first_ts = next((ts for _line, _low, ts in parsed_lines if ts), None)
        if first_ts:
            covered = (current_time - first_ts).total_seconds()
            chain["sync_stalled"] = covered > STALL_THRESHOLD_SECONDS

    ref_time = latest_new_tip_time or latest_activity_time
    age = max(0, int((current_time - ref_time).total_seconds())) if ref_time else None
    health_data["node"]["network"] = calculate_network_status(age)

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
    """Cap the health log and, if enabled, drop entries from before the node started."""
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
    peers = data["peers"]["active_count"]
    latest = data.get("versions", {}).get("latest_release")
    ver_str = f"{ver} (latest: {latest})" if latest else ver
    print(
        f"[{data['timestamp']}] Health: {data['overall_health']} | "
        f"Service: {data['service']['active_state']} | "
        f"Outbound peers: {peers if peers is not None else 'unknown'} | "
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
