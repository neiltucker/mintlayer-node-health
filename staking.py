"""Staking check and control for the Mintlayer health monitor. Standard library only.

    staking.py watch      check the wallet regularly and write the result to a file (service)
    staking.py status     show whether this machine is staking
    staking.py start      start staking now and after every restart (sudo)
    staking.py stop       stop staking, and keep it stopped after a restart (sudo)
    staking.py restart    restart the staking wallet (sudo)

The wallet's RPC login can do far more than read the staking status: with an unlocked
wallet it can spend coins. So only "watch" (running as the wallet's own user) and "start"
or "restart" (running as root) ever read it. The parser and the web API see nothing but
the result file, which holds a few numbers and flags.
"""
import base64
import ipaddress
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONFIG_FILE = "/etc/mintlayer-health.env"

if __name__ == "__main__":
    # Under systemd the settings are already in the environment. For the command they are not.
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as _f:
            for _line in _f:
                _key, _sep, _value = _line.strip().partition("=")
                if _sep and _key.startswith("ML_"):
                    os.environ.setdefault(_key, _value.strip().strip("\"'"))
    except OSError:
        pass

NODE_UNIT = os.environ.get("ML_SYSTEMD_UNIT", "mintlayer-node@mainnet.service")
STAKING_UNIT = os.environ.get("ML_STAKING_UNIT", "mintlayer-staking.service")
STAKING_ACCOUNT = int(os.environ.get("ML_STAKING_ACCOUNT", "0"))
WALLET_COOKIE_FILE = os.environ.get("ML_WALLET_COOKIE_FILE", "/run/mintlayer-staking/wallet.cookie")
WALLET_RPC_URL = os.environ.get(
    "ML_WALLET_RPC_URL",
    "http://127.0.0.1:13034" if "testnet" in NODE_UNIT else "http://127.0.0.1:3034",
)
STATUS_FILE = os.environ.get("ML_STAKING_STATUS_FILE", "/run/mintlayer-staking-check/status.json")
CHECK_INTERVAL = int(os.environ.get("ML_STAKING_CHECK_INTERVAL", "30"))
# A wallet that lost its node takes about 10 seconds to answer each call.
RPC_TIMEOUT_SECONDS = 30
STATUS_MAX_AGE_SECONDS = CHECK_INTERVAL + 4 * RPC_TIMEOUT_SECONDS
# The wallet is normally level with the node, or one block behind for a moment.
MAX_WALLET_LAG = int(os.environ.get("ML_STAKING_MAX_LAG", "3"))
START_WAIT_SECONDS = 90

REASONS = {
    "ok": "The wallet is staking and follows the node.",
    "service_missing": "The staking service is not installed.",
    "service_not_running": "The staking service is not running.",
    "staking_off": "The wallet is open, but staking is not switched on.",
    "wallet_disconnected": "The wallet has lost its connection to the node. It needs a restart.",
    "wallet_behind": "The wallet is behind the node.",
    "node_syncing": "The node is still syncing, so it can't produce blocks yet.",
    "wallet_not_answering": "The staking service is running, but its wallet is not answering.",
    "login_failed": "The staking check could not log in to the wallet.",
    "no_recent_check": "There is no recent result from the staking check service.",
    "service_state_unknown": "systemd could not be asked about the staking service.",
}


class WalletError(Exception):
    """A failed check. The code is one of a fixed set, so no wallet text is ever passed on."""


class RemoteError(Exception):
    """The wallet answered, but with an error."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# No proxies and no redirects, so the login can only ever go to the configured address.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def is_loopback_url(url):
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        return parts.scheme == "http" and (
            host == "localhost" or ipaddress.ip_address(host).is_loopback
        )
    except ValueError:
        return False


def read_login():
    # Read on every check: the wallet writes a new cookie each time it starts.
    try:
        with open(WALLET_COOKIE_FILE, "r", encoding="utf-8") as f:
            login = f.read().strip()
    except FileNotFoundError:
        raise WalletError("wallet_not_answering") from None
    except (OSError, UnicodeDecodeError):
        raise WalletError("login_failed") from None
    return base64.b64encode(login.encode("utf-8")).decode("ascii")


def wallet_call(token, method, params):
    """Only ever used with the three read-only methods in check_wallet()."""
    request = urllib.request.Request(
        WALLET_RPC_URL,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"},
    )
    try:
        with _opener.open(request, timeout=RPC_TIMEOUT_SECONDS) as resp:
            reply = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise WalletError("login_failed" if e.code == 401 else "wallet_not_answering") from None
    except (OSError, ValueError):
        raise WalletError("wallet_not_answering") from None
    if not isinstance(reply, dict) or "result" not in reply:
        raise RemoteError
    return reply["result"]


def check_wallet():
    """Ask the wallet for its staking state. Changes nothing."""
    status = {
        "checked_at": int(time.time()),
        "error": None,
        "staking": None,
        "node_connected": None,
        "node_syncing": None,
        "node_height": None,
        "wallet_height": None,
    }
    try:
        if not is_loopback_url(WALLET_RPC_URL):
            raise WalletError("login_failed")
        token = read_login()
        try:
            status["staking"] = (
                wallet_call(token, "staking_status", {"account": STAKING_ACCOUNT}) == "Staking"
            )
        except RemoteError:
            # For example an account that doesn't exist
            status["staking"] = False
        # "Staking" only means that staking was switched on. The wallet keeps saying so after
        # it has lost the node for good, so its connection and height are checked as well.
        try:
            wallet_height = wallet_call(token, "wallet_best_block", {})["height"]
            node = wallet_call(token, "node_chainstate_info", {})
            status["node_connected"] = True
            status["wallet_height"] = int(wallet_height)
            status["node_height"] = int(node["best_block_height"])
            status["node_syncing"] = bool(node["is_initial_block_download"])
        except RemoteError:
            status["node_connected"] = False
        except (KeyError, TypeError, ValueError):
            raise WalletError("wallet_not_answering") from None
    except WalletError as e:
        status["error"] = str(e)
    status["checked_at"] = int(time.time())
    return status


def write_status(status):
    tmp_path = STATUS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(status, f, separators=(",", ":"))
        os.fchmod(f.fileno(), 0o644)
    os.replace(tmp_path, STATUS_FILE)


def read_status():
    """The latest result, or None. Written by another user, so nothing in it is trusted."""
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            raw = json.loads(f.read(4096))
        if not isinstance(raw, dict):
            return None
        age = time.time() - int(raw["checked_at"])
        if not -60 <= age <= STATUS_MAX_AGE_SECONDS:
            return None

        def typed(key, kind):
            value = raw.get(key)
            return value if type(value) is kind else None

        error = typed("error", str)
        return {
            "checked_at": int(raw["checked_at"]),
            "error": error if error is None or error in REASONS else "wallet_not_answering",
            "staking": typed("staking", bool),
            "node_connected": typed("node_connected", bool),
            "node_syncing": typed("node_syncing", bool),
            "node_height": typed("node_height", int),
            "wallet_height": typed("wallet_height", int),
        }
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def get_service_state(unit=None):
    """systemd ActiveState, "missing" if the unit doesn't exist, or "unknown"."""
    try:
        res = subprocess.run(
            ["systemctl", "show", unit or STAKING_UNIT, "--property=LoadState,ActiveState"],
            capture_output=True, text=True, check=False, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    props = dict(x.split("=", 1) for x in res.stdout.splitlines() if "=" in x)
    if props.get("LoadState") == "not-found":
        return "missing"
    return props.get("ActiveState") or "unknown"


def classify(service_state, status):
    """Returns (state, reason). States: staking, not_staking, out_of_sync, unknown."""
    if service_state == "unknown":
        return "unknown", "service_state_unknown"
    if service_state == "missing":
        return "not_staking", "service_missing"
    if service_state != "active":
        return "not_staking", "service_not_running"
    if status is None:
        return "unknown", "no_recent_check"
    if status["error"]:
        return "unknown", status["error"]
    if not status["staking"]:
        return "not_staking", "staking_off"
    if not status["node_connected"]:
        return "out_of_sync", "wallet_disconnected"
    if status["node_syncing"]:
        return "out_of_sync", "node_syncing"
    if status["node_height"] is None or status["wallet_height"] is None:
        return "unknown", "wallet_not_answering"
    if status["node_height"] - status["wallet_height"] > MAX_WALLET_LAG:
        return "out_of_sync", "wallet_behind"
    return "staking", "ok"


# --- service -------------------------------------------------------------------------

def _stop(_signum, _frame):
    raise KeyboardInterrupt


def watch():
    signal.signal(signal.SIGTERM, _stop)
    print(f"Checking the wallet at {WALLET_RPC_URL} every {CHECK_INTERVAL}s -> {STATUS_FILE}", flush=True)
    last = None
    try:
        while True:
            status = check_wallet()
            write_status(status)
            # The heights change all the time, so log changes of the verdict only.
            state, reason = classify("active", status)
            if (state, reason) != last:
                print(f"{state}: {REASONS[reason]}", flush=True)
                last = (state, reason)
            time.sleep(CHECK_INTERVAL)
    except KeyboardInterrupt:
        return 0


# --- command -------------------------------------------------------------------------

LOG_HINTS = (
    ("database is locked", "The wallet file is open in another program. Close that wallet first."),
    ("Wallet is locked", "The wallet has a password. This service can't unlock it, see the README."),
    ("No staking pool found", "This wallet account has no staking pool. Check the wallet file and account number."),
    ("status code: 401", "The node rejected the wallet's login. This can happen for a moment after a node restart."),
    ("Connection refused", "The node is not answering yet."),
    (".cookie", "The node's login file was not found. Is the node running?"),
)


def explain_failure(since):
    try:
        res = subprocess.run(
            ["journalctl", "--no-pager", "-o", "cat", "-n", "40", "-u", STAKING_UNIT, f"--since=@{int(since)}"],
            capture_output=True, text=True, errors="replace", check=False, timeout=10,
        )
        lines = res.stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        lines = []
    for line in reversed(lines):
        for text, hint in LOG_HINTS:
            if text in line:
                return hint
    return None


def print_status(service_state, status):
    state, reason = classify(service_state, status)
    label = {"staking": "YES", "not_staking": "NO", "out_of_sync": "NO", "unknown": "UNKNOWN"}[state]
    print(f"Staking:  {label}. {REASONS[reason]}")
    print(f"Service:  {STAKING_UNIT} ({service_state})")
    if status and status["wallet_height"] is not None:
        print(f"Height:   wallet {status['wallet_height']:,}, node {status['node_height']:,}")
    return state


def show_status():
    service_state = get_service_state()
    # Root can ask the wallet directly. Everybody else gets the latest regular check.
    status = check_wallet() if os.geteuid() == 0 and service_state == "active" else read_status()
    state = print_status(service_state, status)
    if state == "staking":
        print("New blocks on your pool's explorer page are the final proof.")
    return 0 if state == "staking" else 1


def systemctl(*args):
    return subprocess.run(["systemctl", *args], check=False).returncode


def start(force_restart=False):
    service_state = get_service_state()
    if service_state == "missing":
        print(f"{STAKING_UNIT} is not installed. Create it with: sudo ./install.sh --staking-wallet <file>")
        return 1
    if get_service_state(NODE_UNIT) != "active":
        print(f"The node ({NODE_UNIT}) is not running. Start it first.")
        return 1
    since = time.time()
    # Also enables it, so that staking comes back after a restart of the node or computer.
    if systemctl("enable", "--quiet", STAKING_UNIT) != 0:
        return 1
    if service_state == "active":
        reason = classify(service_state, check_wallet())[1]
        # These sort themselves out; a restart would only cost time.
        if not force_restart and reason in ("ok", "node_syncing", "wallet_behind"):
            print("The staking service is already running.")
            return show_status()
        force_restart = True
    if systemctl("restart" if force_restart else "start", STAKING_UNIT) != 0:
        print("The service did not start.", explain_failure(since) or "")
        return 1

    print(f"Started. Waiting up to {START_WAIT_SECONDS} seconds for the wallet ...", flush=True)
    while True:
        time.sleep(3)
        service_state = get_service_state()
        status = check_wallet() if service_state == "active" else None
        state, reason = classify(service_state, status)
        if state == "staking" or reason == "node_syncing" or time.time() - since > START_WAIT_SECONDS:
            break
    if print_status(service_state, status) == "staking":
        return 0
    if reason == "node_syncing":
        print("Staking begins by itself once the node is synced.")
        return 0
    hint = explain_failure(since)
    if hint:
        print(f"Cause:    {hint}")
    print(f"The service keeps trying. Log: sudo journalctl -u {STAKING_UNIT} -n 30")
    print("To give up: sudo mintlayer-staking stop")
    return 1


def stop():
    if get_service_state() == "missing":
        print(f"{STAKING_UNIT} is not installed.")
        return 1
    if systemctl("disable", "--quiet", "--now", STAKING_UNIT) != 0:
        return 1
    print("Stopped. Staking stays off until you run: sudo mintlayer-staking start")
    return 0


def main(args):
    commands = {
        "watch": watch, "status": show_status, "start": start, "stop": stop,
        "restart": lambda: start(force_restart=True),
    }
    if len(args) != 1 or args[0] not in commands:
        print("Usage: mintlayer-staking status | start | stop | restart", file=sys.stderr)
        return 2
    if args[0] in ("start", "stop", "restart") and os.geteuid() != 0:
        print(f"Run this with sudo: sudo mintlayer-staking {args[0]}", file=sys.stderr)
        return 1
    return commands[args[0]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
