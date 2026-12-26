import base64
import ipaddress
import json
import math
import os
import re
import signal
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from dateutil import parser as date_parser

import staking

# Configurable via environment variables for multi-operator deployments
LOG_DIR = os.path.expanduser(os.environ.get("ML_LOG_DIR", "~/.mintlayer/mainnet/logs"))
HEALTH_LOG = os.path.join(LOG_DIR, os.environ.get("ML_HEALTH_LOG_NAME", "mintlayer-health.log"))

PEERS_FILE = os.path.join(LOG_DIR, "mintlayer-peers.json")
HOURLY_FILE = os.path.join(LOG_DIR, "mintlayer-health-hourly.json")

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

# The node's RPC adds inbound peers and ping times. By default the parser uses the cookie
# file that the node creates at startup, if it is allowed to read it. A file holding
# "username:password" can be given instead.
RPC_LOOKUP = os.environ.get("ML_RPC_LOOKUP", "auto").lower() not in ("0", "false", "no", "off")
RPC_CREDENTIALS_FILE = os.path.expanduser(os.environ.get("ML_RPC_CREDENTIALS_FILE", ""))
RPC_URL = os.environ.get(
    "ML_RPC_URL",
    "http://127.0.0.1:13030" if "testnet" in SYSTEMD_UNIT else "http://127.0.0.1:3030",
)

# Staking: off unless turned on, so that nodes without a pool are not affected.
STAKING_MONITOR = os.environ.get("ML_STAKING_MONITOR", "off").lower() in ("1", "true", "yes", "on")
STAKING_GRACE_SECONDS = int(os.environ.get("ML_STAKING_GRACE", "300"))

# Optional: ask a Mintlayer indexer whether the pool still finds blocks. This sends the
# pool ID to that server.
POOL_CHECK = os.environ.get("ML_POOL_CHECK", "off").lower() in ("1", "true", "yes", "on")
POOL_ID = os.environ.get("ML_POOL_ID", "").strip()
POOL_API_URL = os.environ.get("ML_POOL_API_URL", "https://api-server.mintlayer.org/api/v2").rstrip("/")
POOL_CHECK_INTERVAL_SECONDS = int(os.environ.get("ML_POOL_CHECK_INTERVAL", "1800"))
POOL_HISTORY_DAYS = 30
# The 30-day count is slow for the server and changes little, so it is asked for less often.
POOL_HISTORY_REFRESH_SECONDS = 6 * 3600
# The public server can take 20 seconds to answer.
POOL_API_TIMEOUT_SECONDS = 60
# How long the last good answer is kept while the indexer can't be reached.
POOL_KEEP_SECONDS = 3 * 3600
# How many blocks the pool should have found, on average, before silence is reported.
# Blocks come at random: a gap this long happens by chance about 0.4% of the time.
POOL_QUIET_EXPECTED_BLOCKS = 5.5
POOL_MIN_QUIET_HOURS = 24
# An indexer further behind than this can't tell whether the pool is quiet.
POOL_MAX_INDEXER_LAG_BLOCKS = 30

HOURLY_RETENTION_HOURS = 30 * 24
HOURLY_SAVE_SECONDS = 300
RECENT_PEER_HOURS = 24
MAX_RECENT_PEERS = 100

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
    "|Peer disconnected, peer_id|dead peer detected|Outbound connection to .* failed"
)

LEVEL_RE = re.compile(r"\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+(TRACE|DEBUG|INFO|WARN|ERROR)\b")
PEER_ACCEPTED_RE = re.compile(r"new peer accepted,\s*peer_id:\s*(\d+)", re.I)
PEER_ROLE_RE = re.compile(r"\brole:\s*(\w+)", re.I)
PEER_USER_AGENT_RE = re.compile(r"user agent:\s*([^\r\n]+)", re.I)
PEER_ADDRESS_RE = re.compile(r"\baddress:\s*(?:SocketAddress\()?\"?([^\s,\")]+)", re.I)
# Mintlayer Core v1.5.1, logged at info for outbound connections
CONNECTION_CLOSED_RE = re.compile(
    r"connection closed,\s*peer_id:\s*(\d+)"
    r"(?:,\s*address:\s*([^\s,]+),\s*direction:\s*(\w+),\s*initiated_by:\s*(\w+)"
    r",\s*uptime:\s*([^,]+),\s*reason:\s*(.*))?",
    re.I,
)
DIAL_FAILED_RE = re.compile(
    r"outbound connection to\s+(\S+)\s+failed(?:\s*\(role:\s*(\w+)\))?:?\s*(.*)", re.I
)
# Needs a colon inside the brackets, so that a process id such as "daemon[123]:" doesn't match
IPV6_ADDRESS_RE = re.compile(r"\[[0-9a-fA-F]*:[0-9a-fA-F:.]*(?:%\w+)?\]:\d")
PEER_CLOSED_RES = (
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


def find_cookie_file(unit, user, exec_start):
    """Work out where the node keeps its RPC cookie, from its systemd service."""
    m = re.search(r"--data-?dir[= ](\S+)", exec_start)
    if m:
        return os.path.join(m.group(1), ".cookie")
    chain = unit.partition("@")[2].partition(".")[0]
    if chain not in ("mainnet", "testnet", "regtest", "signet"):
        m = re.search(r"\b(mainnet|testnet|regtest|signet)\b", exec_start)
        chain = m.group(1) if m else "mainnet"
    home = os.path.expanduser(f"~{user or 'root'}")
    return os.path.join(home, ".mintlayer", chain, ".cookie") if home.startswith("/") else None


def get_systemd_runtime_info(unit=SYSTEMD_UNIT):
    """Query systemd for active state, MainPID, InvocationID, and start time."""
    info = {
        "active_state": "unknown",
        "main_pid": None,
        "invocation_id": None,
        "start_time": None,
        "start_dt": None,
        "uptime_seconds": None,
        "cookie_file": None,
    }
    try:
        res = subprocess.run(
            [
                "systemctl",
                "show",
                unit,
                "--property=ActiveState,MainPID,InvocationID,ExecMainStartTimestamp,User,ExecStart",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            # Force UTC so the timestamp never carries an ambiguous zone name.
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
        if res.returncode != 0:
            print(f"Warning: systemctl could not query {unit}: {res.stderr.strip()}", flush=True)
        props = {}
        for line in res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()

        info["active_state"] = props.get("ActiveState", "unknown")
        pid_str = props.get("MainPID", "0")
        if pid_str.isdigit() and int(pid_str) > 0:
            info["main_pid"] = int(pid_str)

        info["cookie_file"] = find_cookie_file(unit, props.get("User", ""), props.get("ExecStart", ""))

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
    """Follows peer connections over the whole node invocation, from the logs.

    The first poll scans all peer events of the invocation; later polls only read
    new ones. Peer ids are never reused within a run of the node, so reading an
    event twice is harmless.

    Only outbound peers are reported: the node logs inbound peers at debug level only.
    Feeler connections are short-lived probes and are left out too.
    """

    def __init__(self):
        self.reset(None)

    def reset(self, key):
        self.key = key
        self.peers = {}
        # Latest closed or failed connection per address
        self.recent = {}
        self.last_scan = None
        self.next_try = 0.0
        self.saw_any_event = False
        self.saw_start = False

    def _add_recent(self, status, address, role, ts, reason, initiated_by=None, user_agent=None):
        if not address or ts is None:
            return
        old = self.recent.get(address)
        if old and ts <= old["ts"]:
            return
        self.recent[address] = {
            "ts": ts,
            "address": address,
            "role": role or (old["role"] if old else None),
            # Only learned once a peer has connected, so keep the last known value.
            "user_agent": user_agent or (old["user_agent"] if old else None),
            "status": status,
            "reason": reason,
            "initiated_by": initiated_by,
            "count": (old["count"] if old else 0) + 1,
        }

    def _on_closed(self, m, ts):
        peer_id, address, direction, initiated_by, uptime, reason = m.groups()
        peer = self.peers.pop(peer_id, None)
        role = peer["role"] if peer else None
        reason = (reason or "").strip()
        if is_feeler(role) or "feeler connection" in reason.lower():
            return
        if direction and direction.lower() == "inbound":
            role = "Inbound"
        # The uptime is unknown if the connection ended before the handshake completed.
        failed = peer is None and (uptime or "").strip().lower() == "unknown"
        self._add_recent(
            "failed" if failed else "closed",
            address or (peer["address"] if peer else None),
            role,
            ts,
            reason or None,
            initiated_by,
            peer["user_agent"] if peer else None,
        )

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
                address = PEER_ADDRESS_RE.search(line)
                ua = PEER_USER_AGENT_RE.search(line)
                self.peers[m.group(1)] = {
                    "address": address.group(1) if address else None,
                    "role": role.group(1) if role else None,
                    "user_agent": ua.group(1).strip() if ua else "unknown",
                    "since": extract_timestamp_from_line(line),
                }
                continue

            m = CONNECTION_CLOSED_RE.search(line)
            if m:
                self.saw_any_event = True
                self._on_closed(m, extract_timestamp_from_line(line))
                continue

            m = DIAL_FAILED_RE.search(line)
            if m:
                if not is_feeler(m.group(2)):
                    self._add_recent(
                        "failed",
                        m.group(1),
                        m.group(2),
                        extract_timestamp_from_line(line),
                        m.group(3).strip() or None,
                    )
                continue

            for pattern in PEER_CLOSED_RES:
                m = pattern.search(line)
                if m:
                    self.saw_any_event = True
                    self.peers.pop(m.group(1), None)
                    break

        cutoff = datetime.now(timezone.utc) - timedelta(hours=RECENT_PEER_HOURS)
        kept = sorted(
            (x for x in self.recent.values() if x["ts"] >= cutoff),
            key=lambda x: x["ts"],
            reverse=True,
        )[:MAX_RECENT_PEERS]
        self.recent = {x["address"]: x for x in kept}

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

    def outbound(self):
        """Open outbound peers, by peer id."""
        return {
            peer_id: peer
            for peer_id, peer in self.peers.items()
            if not is_feeler(peer["role"]) and direction_of(peer["role"]) == "outbound"
        }

    def result(self):
        """Returns (count, complete); count is None when unknown."""
        if not self.saw_start and not self.outbound():
            # Older events were dropped from the log, so zero can't be trusted.
            return None, False
        return len(self.outbound()), self.saw_start


def split_user_agent(text):
    """Split "MintlayerCore v1.5.1" into name and version; version is None if absent."""
    m = re.match(r"^(.*?)\s+v(\d\S*)$", (text or "").strip())
    return (m.group(1), m.group(2)) if m else ((text or "").strip() or None, None)


def is_feeler(role):
    return bool(role) and role.lower() == "feeler"


def direction_of(role):
    return "inbound" if role and role.lower() == "inbound" else "outbound"


_peer_tracker = PeerTracker()


class RpcError(Exception):
    """An RPC problem, described without any credentials."""


class RpcUnavailable(RpcError):
    """The automatic lookup has no login it may use. Not a fault, just less detail."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# No proxies and no redirects, so the login can only ever go to the configured address.
_rpc_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def is_loopback_url(url):
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        return parts.scheme == "http" and (
            host == "localhost" or ipaddress.ip_address(host).is_loopback
        )
    except ValueError:
        return False


def read_rpc_credentials(cookie_file):
    # Read again on every poll: the node writes a new cookie each time it starts.
    path = RPC_CREDENTIALS_FILE or cookie_file
    if not path:
        raise RpcUnavailable("the node's cookie file could not be located")
    try:
        mode = os.stat(path).st_mode
        with open(path, "r", encoding="utf-8") as f:
            credentials = f.read().strip()
    except (OSError, UnicodeDecodeError) as e:
        if RPC_CREDENTIALS_FILE:
            raise RpcError(f"cannot read the credentials file ({type(e).__name__})") from None
        if isinstance(e, PermissionError):
            raise RpcUnavailable("the parser is not allowed to read the node's cookie file") from None
        if isinstance(e, FileNotFoundError):
            raise RpcUnavailable("the node has no cookie file") from None
        raise RpcUnavailable(f"the node's cookie file can't be read ({type(e).__name__})") from None
    if mode & (stat.S_IRWXO | stat.S_IWGRP):
        raise RpcError("the credentials file is open to other users; run chmod 600 on it")
    if ":" not in credentials:
        raise RpcError("the credentials file must contain username:password")
    return credentials


def fetch_rpc_peers(cookie_file):
    """Get the connected peers from the node.

    The RPC login gives full control of the node, so this is deliberately the only
    RPC call in the program: it reads the peer list and changes nothing.
    """
    if not is_loopback_url(RPC_URL):
        raise RpcError("ML_RPC_URL must be an http address on this machine")
    token = base64.b64encode(read_rpc_credentials(cookie_file).encode("utf-8")).decode("ascii")
    request = urllib.request.Request(
        RPC_URL,
        data=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "p2p_get_connected_peers", "params": {}}
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"},
    )
    try:
        with _rpc_opener.open(request, timeout=10) as resp:
            reply = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise RpcError("the node rejected the login (HTTP 401)") from None
        raise RpcError(f"the node answered HTTP {e.code}") from None
    except (OSError, ValueError) as e:
        raise RpcError(f"no usable answer from the node ({type(e).__name__})") from None
    peers = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(peers, list) or not all(isinstance(x, dict) for x in peers):
        raise RpcError("the node returned an error instead of a peer list")
    return peers


def iso_or_none(dt):
    return dt.isoformat() if dt else None


_last_rpc_message = ""


def note_rpc_state(message):
    """Print RPC problems once, not on every poll."""
    global _last_rpc_message
    if message != _last_rpc_message:
        print(message, flush=True)
        _last_rpc_message = message


def build_peer_report(active, cookie_file, current_time):
    """Combine log and RPC data into the peer list and the summary for /health."""
    logged = _peer_tracker.peers
    connected = []
    source = "log"
    rpc_status = "off"
    rpc_error = None

    if RPC_LOOKUP and active:
        try:
            for p in fetch_rpc_peers(cookie_file):
                role = str(p.get("peer_role") or "")
                if is_feeler(role):
                    continue
                peer_id = str(p.get("peer_id"))
                last_block = p.get("last_tip_block_time")
                connected.append({
                    "peer_id": peer_id,
                    "address": p.get("address"),
                    "direction": direction_of(role),
                    "role": role or None,
                    "software": p.get("user_agent"),
                    "version": p.get("software_version"),
                    "connected_since": iso_or_none(logged.get(peer_id, {}).get("since")),
                    "ping_ms": p.get("ping_last"),
                    "ping_wait_ms": p.get("ping_wait"),
                    "ban_score": p.get("ban_score"),
                    "last_block_time": iso_or_none(
                        datetime.fromtimestamp(last_block, timezone.utc)
                        if isinstance(last_block, (int, float)) else None
                    ),
                })
            source, rpc_status = "rpc", "ok"
            note_rpc_state("Node RPC: peer list received")
        except RpcError as e:
            connected = []
            rpc_status = "unavailable" if isinstance(e, RpcUnavailable) else "error"
            rpc_error = str(e)
            note_rpc_state(f"Node RPC not used, peers come from the logs: {e}")

    if source == "rpc":
        inbound = sum(1 for p in connected if p["direction"] == "inbound")
        outbound = len(connected) - inbound
        count, complete = len(connected), True
    elif active:
        for peer_id, p in _peer_tracker.outbound().items():
            connected.append({
                "peer_id": peer_id,
                "address": p["address"],
                "direction": "outbound",
                "role": p["role"],
                "software": split_user_agent(p["user_agent"])[0],
                "version": split_user_agent(p["user_agent"])[1],
                "connected_since": iso_or_none(p["since"]),
                "ping_ms": None,
                "ping_wait_ms": None,
                "ban_score": None,
                "last_block_time": None,
            })
        count, complete = _peer_tracker.result()
        inbound, outbound = None, count
    else:
        # A stopped node has no peers, whatever the log says.
        count, complete, inbound, outbound = 0, True, 0, 0

    user_agents = {}
    for p in connected:
        name = p["software"] or "unknown"
        if p["version"]:
            name += f' v{p["version"]}'
        user_agents[name] = user_agents.get(name, 0) + 1

    open_addresses = {p["address"] for p in connected}
    recent = [
        {
            "address": x["address"],
            "direction": direction_of(x["role"]),
            "role": x["role"],
            "software": split_user_agent(x["user_agent"])[0],
            "version": split_user_agent(x["user_agent"])[1],
            "status": x["status"],
            "time": iso_or_none(x["ts"]),
            "reason": x["reason"],
            "initiated_by": x["initiated_by"],
            "count": x["count"],
        }
        for x in _peer_tracker.recent.values()
        if x["address"] not in open_addresses
    ]

    summary = {
        "active_count": count,
        "peers_estimate": count,
        "outbound_count": outbound,
        "inbound_count": inbound,
        "source": source,
        "scope": "all" if source == "rpc" else "outbound",
        "count_complete": complete,
        "rpc_status": rpc_status,
        "rpc_error": rpc_error,
        "user_agents": user_agents,
    }
    report = {
        "timestamp": current_time.isoformat(),
        "source": source,
        "scope": summary["scope"],
        "complete": complete,
        "rpc_status": rpc_status,
        "rpc_error": rpc_error,
        "connected": connected,
        "recent": recent,
    }
    return summary, report


def write_private_json(path, data):
    """Replace a file in one step, readable by the current user and group only."""
    tmp_path = path + ".tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp_path, path)


class StakingMonitor:
    """Combines the staking service's state with the result of the staking check."""

    def __init__(self):
        self.bad_since = None

    def update(self):
        service_state = staking.get_service_state()
        status = staking.read_status()
        state, reason = staking.classify(service_state, status)
        now = time.monotonic()
        if state == "staking":
            self.bad_since = None
        elif self.bad_since is None:
            self.bad_since = now
        seconds = int(now - self.bad_since) if self.bad_since is not None else None
        checked_at = status["checked_at"] if status else None
        return {
            "state": state,
            "reason": reason,
            # Restarts take a moment, so health is only affected after the grace period.
            "problem": seconds is not None and seconds >= STAKING_GRACE_SECONDS,
            "not_staking_seconds": seconds,
            "service_state": service_state,
            "wallet_height": status["wallet_height"] if status else None,
            "node_height": status["node_height"] if status else None,
            "checked_at": iso_or_none(
                datetime.fromtimestamp(checked_at, timezone.utc) if checked_at else None
            ),
        }


class PoolMonitor:
    """Asks an indexer how many blocks the pool found. Never affects overall_health.

    The requests run in the background, so a slow server can't hold up the health checks.
    """

    EMPTY = {"blocks_30d": None, "recent_blocks": None, "recent_hours": None, "checked_at": None}

    def __init__(self):
        self.next_check = 0.0
        self.thread = None
        self.good_at = None
        self.total = None
        self.total_at = None
        self.result = {"state": "unknown", "error": "the first check is still running", **self.EMPTY}

    @staticmethod
    def _get(path):
        request = urllib.request.Request(
            f"{POOL_API_URL}/{path}", headers={"User-Agent": "mintlayer-log-parser"}
        )
        with urllib.request.urlopen(request, timeout=POOL_API_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _count(self, start, end):
        reply = self._get(f"pool/{POOL_ID}/block-stats?from={start}&to={end}")
        return int(reply["block_count"])

    def _check(self, best_block):
        if not re.fullmatch(r"[a-z]{2,10}1[a-z0-9]{20,120}", POOL_ID):
            return {"state": "unknown", "error": "ML_POOL_ID is missing or not a pool ID"}
        if not POOL_API_URL.startswith("https://") and not staking.is_loopback_url(POOL_API_URL):
            return {"state": "unknown", "error": "ML_POOL_API_URL must use https"}
        try:
            tip = int(self._get("chain/tip")["block_height"])
            if best_block is not None and best_block - tip > POOL_MAX_INDEXER_LAG_BLOCKS:
                return {"state": "unknown", "error": "the indexer is behind the chain"}
            now = int(time.time())
            if self.total_at is None or now - self.total_at >= POOL_HISTORY_REFRESH_SECONDS:
                self.total = self._count(now - POOL_HISTORY_DAYS * 86400, now)
                self.total_at = now
            total = self.total
            # A pool that finds many blocks is suspicious after a day, a small one much later.
            max_hours = POOL_HISTORY_DAYS * 24
            hours = max_hours
            if total:
                expected = math.ceil(POOL_QUIET_EXPECTED_BLOCKS * max_hours / total)
                hours = min(max_hours, max(POOL_MIN_QUIET_HOURS, expected))
            recent = total if hours == max_hours else self._count(now - hours * 3600, now)
        except urllib.error.HTTPError as e:
            reason = "the indexer doesn't know this pool" if e.code == 404 else f"the indexer answered HTTP {e.code}"
            return {"state": "unknown", "error": reason}
        except (OSError, ValueError, KeyError, TypeError) as e:
            return {"state": "unknown", "error": f"no usable answer from the indexer ({type(e).__name__})"}
        return {
            "state": "active" if recent else "quiet",
            "error": None,
            "blocks_30d": total,
            "recent_blocks": recent,
            "recent_hours": hours,
        }

    def _run(self, best_block):
        try:
            result = self._check(best_block)
        except Exception as e:
            result = {"state": "unknown", "error": f"the check failed ({type(e).__name__})"}
        now = time.monotonic()
        if result["error"] is None:
            self.good_at = now
        elif self.good_at is not None and now - self.good_at < POOL_KEEP_SECONDS:
            return
        self.result = {**self.EMPTY, **result, "checked_at": datetime.now(timezone.utc).isoformat()}

    def update(self, best_block):
        """Returns the latest result and starts a new check when one is due."""
        now = time.monotonic()
        if now >= self.next_check and not (self.thread and self.thread.is_alive()):
            self.next_check = now + POOL_CHECK_INTERVAL_SECONDS
            self.thread = threading.Thread(target=self._run, args=(best_block,), daemon=True)
            self.thread.start()
        return self.result


_staking_monitor = StakingMonitor()
_pool_monitor = PoolMonitor()


class HourlyHistory:
    """Counts snapshots per hour and health state, kept for 30 days."""

    def __init__(self):
        self.hours = {}
        self.last_save = None

    def load(self):
        try:
            with open(HOURLY_FILE, "r", encoding="utf-8") as f:
                hours = json.load(f)["hours"]
            self.hours = {
                h: {str(k): int(v) for k, v in counts.items()} for h, counts in hours.items()
            }
            return
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            print(f"Warning: hourly history unreadable, starting again: {e}", flush=True)
        # First run: start from the snapshots that are already in the health log.
        try:
            with open(HEALTH_LOG, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                        self._count(date_parser.parse(entry["timestamp"]), entry["overall_health"])
                    except (ValueError, KeyError, TypeError, OverflowError):
                        continue
        except OSError:
            pass

    def _count(self, when, health):
        hour = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")
        counts = self.hours.setdefault(hour, {})
        counts[health] = counts.get(health, 0) + 1

    def add(self, when, health):
        self._count(when, health)
        oldest = when - timedelta(hours=HOURLY_RETENTION_HOURS)
        oldest_key = oldest.strftime("%Y-%m-%dT%H:00:00Z")
        self.hours = {h: c for h, c in self.hours.items() if h >= oldest_key}
        # Not on every poll, to spare the disk
        if self.last_save is None or time.monotonic() - self.last_save >= HOURLY_SAVE_SECONDS:
            self.save()

    def save(self):
        write_private_json(HOURLY_FILE, {"hours": dict(sorted(self.hours.items()))})
        self.last_save = time.monotonic()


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
    if data["service"]["active_state"] == "unknown":
        # systemd could not be asked, which says nothing about the node.
        return "unknown"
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
    # Only present if staking monitoring is on.
    stake = data.get("staking")
    if stake and stake["problem"]:
        # "Can't tell" must not look healthy, but is not proof of a fault either.
        return "unknown" if stake["state"] == "unknown" else "degraded"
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
            "dial_failures_in_window": 0,
            "ipv6_dial_failures_in_window": 0,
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
            if IPV6_ADDRESS_RE.search(line):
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

    peer_summary, peer_report = build_peer_report(
        runtime["active_state"] == "active", runtime.get("cookie_file"), current_time
    )
    health_data["peers"].update(peer_summary)
    health_data["peers"]["dial_failures_in_window"] = dial_failures
    health_data["peers"]["ipv6_dial_failures_in_window"] = ipv6_dial_failures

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

    if STAKING_MONITOR:
        health_data["staking"] = _staking_monitor.update()
    if POOL_CHECK:
        health_data["pool"] = _pool_monitor.update(chain["best_block"])

    health_data["overall_health"] = calculate_health_status(health_data)
    return health_data, runtime.get("start_dt"), peer_report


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
    peers_label = "Peers" if data["peers"]["scope"] == "all" else "Outbound peers"
    latest = data.get("versions", {}).get("latest_release")
    ver_str = f"{ver} (latest: {latest})" if latest else ver
    stake_str = f"Staking: {data['staking']['state']} | " if "staking" in data else ""
    print(
        f"[{data['timestamp']}] Health: {data['overall_health']} | "
        f"Service: {data['service']['active_state']} | "
        f"{peers_label}: {peers if peers is not None else 'unknown'} | "
        f"{stake_str}"
        f"Version: {ver_str} | "
        f"Uptime: {uptime_str}",
        flush=True,
    )


def _stop(_signum, _frame):
    raise KeyboardInterrupt


def main():
    ensure_log_dir()
    signal.signal(signal.SIGTERM, _stop)
    print(f"Monitoring {SYSTEMD_UNIT} every {POLL_INTERVAL}s -> {HEALTH_LOG}", flush=True)
    if not RPC_LOOKUP:
        print("Node RPC: off", flush=True)
    history = HourlyHistory()
    history.load()
    poll_count = 0
    try:
        while True:
            try:
                poll_count += 1
                data, start_dt, peer_report = parse_logs_and_runtime()
                write_health_log(data, start_dt, poll_count)
                write_private_json(PEERS_FILE, peer_report)
                history.add(date_parser.parse(data["timestamp"]), data["overall_health"])
            except Exception as e:
                print(f"Unexpected error: {e}", flush=True)
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        print("\nShutting down...", flush=True)
    finally:
        try:
            history.save()
        except OSError as e:
            print(f"Warning: could not save the hourly history: {e}", flush=True)


if __name__ == "__main__":
    main()
