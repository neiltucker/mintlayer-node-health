#!/usr/bin/env bash
# Allow one monitoring server to reach the health API and block everyone else.
#
#   ./open_health_port.sh <monitoring-server-IP> [port]
#
# Run it again with another IP to allow more servers. This only matters if the API
# listens on a network address (e.g. ML_API_HOST=0.0.0.0); by default it listens on
# 127.0.0.1 and can't be reached from other machines.
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
    echo "Usage: $0 <monitoring-server-IP> [port]" >&2
    exit 2
fi

ip="$1"
port="${2:-${ML_API_PORT:-3033}}"

if ! python3 -c 'import ipaddress, sys; ipaddress.ip_network(sys.argv[1])' "$ip" 2>/dev/null; then
    echo "Not a valid IP address or network: $ip" >&2
    exit 2
fi
if ! [[ "$port" =~ ^[0-9]{1,5}$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); then
    echo "Not a valid port: $port" >&2
    exit 2
fi

# ufw uses the first rule that matches, so the allow rule must come before the deny rule.
sudo ufw deny "$port/tcp"
sudo ufw prepend allow from "$ip" to any port "$port" proto tcp

echo "Done. These rules apply only while ufw is active (check: sudo ufw status numbered)."
