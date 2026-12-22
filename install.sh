#!/usr/bin/env bash
# Install the health monitor as two systemd services next to a Mintlayer node that was
# installed from the official packages. Run it again to upgrade; settings are kept.
#
#   sudo ./install.sh [--chain mainnet|testnet] [--pool-id <pool>] [--show-peer-ips]
#   sudo ./install.sh --uninstall
#
# The parser runs as the node's own user, because only that user may read the RPC login
# that the node creates. The web API runs as a separate user that can't read it.
set -euo pipefail

APP_DIR=/opt/mintlayer-health
CONFIG=/etc/mintlayer-health.env
DATA_DIR=/var/lib/mintlayer-health
API_USER=mintlayer-health
PARSER_UNIT=mintlayer-health-parser.service
API_UNIT=mintlayer-health-api.service
UNIT_DIR=/etc/systemd/system

chain=mainnet
pool_id=
show_ips=
uninstall=

die() { echo "Error: $*" >&2; exit 1; }
usage() { sed -n '2,9s/^# \{0,1\}//p' "$0"; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --chain|--pool-id)
            [[ $# -ge 2 ]] || die "$1 needs a value"
            if [[ "$1" == --chain ]]; then chain="$2"; else pool_id="$2"; fi
            shift 2 ;;
        --show-peer-ips) show_ips=true; shift ;;
        --uninstall) uninstall=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done

[[ $EUID -eq 0 ]] || die "run this with sudo"

if [[ -n "$uninstall" ]]; then
    systemctl disable --now "$API_UNIT" "$PARSER_UNIT" 2>/dev/null || true
    # Fixed paths on purpose: nothing deleted here depends on a variable.
    rm -f /etc/systemd/system/mintlayer-health-api.service
    rm -f /etc/systemd/system/mintlayer-health-parser.service
    rm -rf /opt/mintlayer-health
    systemctl daemon-reload
    echo "Removed. Kept your settings ($CONFIG) and data ($DATA_DIR)."
    exit 0
fi

[[ "$chain" == mainnet || "$chain" == testnet ]] || die "--chain must be mainnet or testnet"
[[ -z "$pool_id" || "$pool_id" =~ ^[a-z]{2,10}1[a-z0-9]{20,120}$ ]] || die "that doesn't look like a pool ID: $pool_id"

src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for f in log_parser.py health_api.py requirements.txt ui/index.html; do
    [[ -f "$src/$f" ]] || die "$f is missing; run this from the extracted folder"
done
[[ "$src" != "$APP_DIR" ]] || die "run this from the extracted folder, not from $APP_DIR"

node_unit="mintlayer-node@$chain.service"
[[ "$(systemctl show "$node_unit" -p LoadState --value)" == loaded ]] \
    || die "$node_unit not found. This installer needs the packaged node service; see the README for a manual setup."
node_user="$(systemctl show "$node_unit" -p User --value)"
[[ -n "$node_user" && "$node_user" != root ]] || die "$node_unit has no user of its own; see the README for a manual setup."
getent passwd "$node_user" >/dev/null || die "the node's user '$node_user' does not exist"
getent group systemd-journal >/dev/null || die "the systemd-journal group does not exist"

python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null || die "Python 3.9 or newer is needed"
python3 -c 'import ensurepip, venv' 2>/dev/null \
    || die "Python venv support is missing. On Ubuntu or Debian: sudo apt install python3-venv"

echo "Node service: $node_unit (user $node_user)"
systemctl is-active --quiet "$node_unit" || echo "Note: that service is not running right now." >&2

# Settings: created once, then only the options given on the command line are changed.
if [[ ! -e "$CONFIG" ]]; then
    cat > "$CONFIG" <<EOF
# Settings for the Mintlayer health monitor. All options are described in the README.
# After a change: sudo systemctl restart $PARSER_UNIT $API_UNIT

# Show full peer IP addresses instead of masked ones
ML_SHOW_PEER_IPS=false

# Your staking pool ID, to add a link to it on the dashboard
ML_POOL_ID=

# Address and port of the dashboard and API
ML_API_HOST=127.0.0.1
ML_API_PORT=3033

# Set to off to use only the node's log, without inbound peers
ML_RPC_LOOKUP=auto

# Set to 1 to stop checking GitHub for new Mintlayer Core releases
ML_SKIP_RELEASE_CHECK=0
EOF
    chmod 644 "$CONFIG"
fi
set_option() {
    if grep -q "^$1=" "$CONFIG"; then
        sed -i "s|^$1=.*|$1=$2|" "$CONFIG"
    else
        printf '%s=%s\n' "$1" "$2" >> "$CONFIG"
    fi
}
if [[ -n "$pool_id" ]]; then set_option ML_POOL_ID "$pool_id"; fi
if [[ -n "$show_ips" ]]; then set_option ML_SHOW_PEER_IPS true; fi
port="$(sed -n 's/^ML_API_PORT=\([0-9]\{1,5\}\)$/\1/p' "$CONFIG" | tail -1)"
port="${port:-3033}"

systemctl stop "$API_UNIT" "$PARSER_UNIT" 2>/dev/null || true
if python3 -c 'import socket, sys; sys.exit(socket.socket().connect_ex(("127.0.0.1", int(sys.argv[1]))) != 0)' "$port"; then
    die "port $port is already in use. Stop any health_api.py you started by hand, then run this again."
fi

getent passwd "$API_USER" >/dev/null \
    || useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$API_USER"

echo "Installing to $APP_DIR ..."
install -d -m 755 "$APP_DIR" "$APP_DIR/ui"
install -m 644 "$src/log_parser.py" "$src/health_api.py" "$src/requirements.txt" "$APP_DIR/"
install -m 644 "$src/ui/index.html" "$APP_DIR/ui/"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install --quiet --disable-pip-version-check --no-cache-dir -r "$APP_DIR/requirements.txt"
chmod -R u=rwX,go=rX "$APP_DIR"

hardening='NoNewPrivileges=yes
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
CapabilityBoundingSet=
UMask=0027'

# Nodes run from a home directory keep their login there.
node_home="$(getent passwd "$node_user" | cut -d: -f6)"
protect_home=yes
case "$node_home" in /home/*|/root*) protect_home=read-only ;; esac

cat > "$UNIT_DIR/$PARSER_UNIT" <<EOF
[Unit]
Description=Mintlayer health monitor: log parser
After=$node_unit network-online.target
Wants=network-online.target

[Service]
# The node's user can read the node's RPC login. The group lets the API read the results.
User=$node_user
Group=$API_USER
SupplementaryGroups=systemd-journal
StateDirectory=mintlayer-health
StateDirectoryMode=0750
EnvironmentFile=-$CONFIG
Environment=ML_LOG_DIR=$DATA_DIR ML_SYSTEMD_UNIT=$node_unit PYTHONDONTWRITEBYTECODE=1
ExecStart=$APP_DIR/.venv/bin/python -u $APP_DIR/log_parser.py
Restart=always
RestartSec=10s
ProtectHome=$protect_home
$hardening

[Install]
WantedBy=multi-user.target
EOF

cat > "$UNIT_DIR/$API_UNIT" <<EOF
[Unit]
Description=Mintlayer health monitor: web API and dashboard
After=$PARSER_UNIT network.target

[Service]
User=$API_USER
Group=$API_USER
EnvironmentFile=-$CONFIG
Environment=ML_LOG_DIR=$DATA_DIR PYTHONDONTWRITEBYTECODE=1
ExecStart=$APP_DIR/.venv/bin/python -u $APP_DIR/health_api.py
Restart=always
RestartSec=10s
ProtectHome=yes
$hardening

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --quiet "$PARSER_UNIT" "$API_UNIT"
systemctl restart "$PARSER_UNIT" "$API_UNIT"

echo "Waiting for the first result ..."
for _ in $(seq 1 45); do
    if result="$(python3 - "$port" 2>/dev/null <<'EOF'
import json, sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
d = json.load(opener.open(f"http://127.0.0.1:{sys.argv[1]}/health", timeout=3))
if d["overall_health"] == "stale":
    sys.exit(1)
p = d["peers"]
rpc = p["rpc_status"] + (f" ({p['rpc_error']})" if p["rpc_error"] else "")
print(f"Health:    {d['overall_health']}\nPeers:     {p['active_count']} ({p['scope']})\nNode RPC:  {rpc}")
EOF
)"; then
        printf '\n%s\nDashboard: http://127.0.0.1:%s/ui/\nSettings:  %s\n' "$result" "$port" "$CONFIG"
        exit 0
    fi
    sleep 2
done
echo "The services were installed but gave no result yet. Check them with:" >&2
echo "  sudo journalctl -u $PARSER_UNIT -u $API_UNIT -n 50" >&2
exit 1
