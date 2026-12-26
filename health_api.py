import ipaddress
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

LOG_DIR = Path(os.environ.get("ML_LOG_DIR", str(Path.home() / ".mintlayer" / "mainnet" / "logs"))).expanduser()
HEALTH_LOG = LOG_DIR / os.environ.get("ML_HEALTH_LOG_NAME", "mintlayer-health.log")
POLL_INTERVAL = int(os.environ.get("ML_POLL_INTERVAL", "30"))
# By default a snapshot is stale after three missed polls, and never before 90 seconds.
STALE_AFTER_SECONDS = int(os.environ.get("ML_STALE_AFTER_SECONDS", str(max(90, 3 * POLL_INTERVAL))))
MAX_HISTORY_LIMIT = 2000
MAX_DEBUG_COUNT = 100
API_VERSION = "0.10.0"

PEERS_FILE = LOG_DIR / "mintlayer-peers.json"
HOURLY_FILE = LOG_DIR / "mintlayer-health-hourly.json"
MAX_HOURLY = 30 * 24
# An hour is shown by the worst state seen in it.
HEALTH_WORST_FIRST = ("critical", "degraded", "unknown", "syncing", "initializing", "healthy")

# Peer addresses belong to other operators, so they are masked unless this is turned on.
SHOW_PEER_IPS = os.environ.get("ML_SHOW_PEER_IPS", "").lower() in ("1", "true", "yes")

# Optional link from the dashboard to a staking pool. Nothing is fetched from the explorer.
POOL_ID = os.environ.get("ML_POOL_ID", "").strip()
EXPLORER_URL = os.environ.get("ML_EXPLORER_URL", "https://explorer.mintlayer.org").rstrip("/")

API_HOST = os.environ.get("ML_API_HOST", "127.0.0.1")
API_PORT = int(os.environ.get("ML_API_PORT", "3033"))

allowed_origins_raw = os.environ.get("ML_CORS_ORIGINS", "")
ALLOWED_ORIGINS = [o.strip() for o in allowed_origins_raw.split(",") if o.strip()]

app = FastAPI(
    title="Mintlayer Node Health API",
    description="Read-only health endpoint for systemd-managed Mintlayer node",
    version=API_VERSION,
)

if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET"],
        allow_headers=["*"],
    )


def normalize_xyz(version_str):
    if not version_str or not isinstance(version_str, str):
        return None
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", version_str.strip(), re.I)
    if not m:
        return None
    return f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"


def read_last_health_entry():
    if not HEALTH_LOG.exists():
        raise FileNotFoundError(f"Health log not found at {HEALTH_LOG}")

    stat = HEALTH_LOG.stat()
    log_age_seconds = max(0, int(time.time() - stat.st_mtime))

    lines = HEALTH_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            node_data = data.get("node", {})
            xyz = normalize_xyz(node_data.get("version"))
            if xyz:
                node_data["version"] = xyz
            if isinstance(data.get("versions"), dict):
                if "current" in data["versions"]:
                    norm_cur = normalize_xyz(data["versions"]["current"])
                    if norm_cur:
                        data["versions"]["current"] = norm_cur
                if "latest_release" in data["versions"]:
                    norm_lat = normalize_xyz(data["versions"]["latest_release"])
                    if norm_lat:
                        data["versions"]["latest_release"] = norm_lat

            data["_meta"] = {
                "log_age_seconds": log_age_seconds,
                "is_stale": log_age_seconds > STALE_AFTER_SECONDS,
            }
            return data
        except json.JSONDecodeError:
            continue

    raise ValueError("No valid JSON entries found in health log")


def pool_url():
    if re.fullmatch(r"[a-z]{2,10}1[a-z0-9]{20,120}", POOL_ID) and EXPLORER_URL.startswith("https://"):
        return f"{EXPLORER_URL}/pool/{POOL_ID}"
    return None


def mask_ip(ip):
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.version == 4:
        first, second = str(ip).split(".")[:2]
        return f"{first}.{second}.x.x"
    first, second = ip.exploded.split(":")[:2]
    return f"{int(first, 16):x}:{int(second, 16):x}:…"


def mask_address(address):
    """Hide the end of an "ip:port" address, and the port."""
    if not isinstance(address, str):
        return None
    host = address.rsplit(":", 1)[0] if address.count(":") == 1 or "]:" in address else address
    try:
        return mask_ip(ipaddress.ip_address(host.strip("[]").split("%")[0]))
    except ValueError:
        return "hidden"


def mask_text(text):
    """Mask any IP address inside a free-text reason."""
    if not isinstance(text, str):
        return text

    def replace(m):
        try:
            ipaddress.ip_address(m.group(0).strip("[]"))
        except ValueError:
            return m.group(0)
        return mask_address(m.group(0))

    text = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", replace, text)
    return re.sub(r"\[?[0-9a-fA-F:]*:[0-9a-fA-F:]*:[0-9a-fA-F:.]*\]?", replace, text)


class DashboardFiles(StaticFiles):
    """Makes browsers check for a new version, so an upgrade shows up at once."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


ui_dir = Path(__file__).resolve().parent / "ui"
if ui_dir.is_dir():
    app.mount("/ui", DashboardFiles(directory=str(ui_dir), html=True), name="ui")


@app.get("/")
def root(request: Request):
    # People get the dashboard, programs get the description of the API.
    if ui_dir.is_dir() and "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/ui/", headers={"Cache-Control": "no-cache", "Vary": "Accept"})
    return {
        "service": "Mintlayer Node Health API",
        "version": API_VERSION,
        "endpoints": {
            "/health": "Latest health snapshot (structured); overall_health is 'stale' if the parser stopped",
            "/health/raw": "Latest snapshot exactly as the parser wrote it, plus _meta",
            "/health/hourly": "Health per hour (?hours=48, up to 720)",
            "/peers": "Connected and recent peers",
            "/status": "Simple status check",
            "/health/history": "Recent history (?limit=100)",
            "/debug/last-entries": "Summary of the last entries (?count=5)",
            "/ui/": "Dashboard",
        },
    }


@app.get("/health")
def health():
    try:
        data = read_last_health_entry()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Health monitoring not available: {e}")

    node_data = data.get("node", {})
    meta = dict(data.get("_meta", {}))
    # An old snapshot says nothing about the node now, so never repeat its verdict as current.
    meta["last_reported_health"] = data.get("overall_health")
    payload = {
        "timestamp": data.get("timestamp"),
        "overall_health": "stale" if meta.get("is_stale") else data.get("overall_health"),
        "meta": meta,
        "service": data.get("service", {}),
        "node": {
            "version": node_data.get("version"),
            "chain": node_data.get("chain"),
            "network": node_data.get("network"),
            "uptime_seconds": node_data.get("uptime_seconds"),
            "start_time": node_data.get("start_time"),
        },
        "chain": data.get("chain", {}),
        "peers": data.get("peers", {}),
        "errors": data.get("errors", {}),
    }
    if isinstance(data.get("versions"), dict) and data["versions"]:
        payload["versions"] = data["versions"]
    # Only there if the parser is set to monitor them
    for key in ("staking", "pool"):
        if isinstance(data.get(key), dict):
            payload[key] = data[key]
    if pool_url():
        payload["links"] = {"pool": pool_url()}
    return payload


@app.get("/health/raw")
def health_raw():
    try:
        return JSONResponse(read_last_health_entry())
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Health monitoring not available: {e}")


@app.get("/status")
def status():
    try:
        data = read_last_health_entry()
        meta = data.get("_meta", {})
        return {
            "status": "stale" if meta.get("is_stale") else data.get("overall_health", "unknown"),
            "timestamp": data.get("timestamp"),
            "log_age_seconds": meta.get("log_age_seconds"),
        }
    except Exception:
        return {"status": "unavailable", "timestamp": None}


@app.get("/health/history")
def health_history(limit: int = Query(100, ge=1, le=MAX_HISTORY_LIMIT)):
    if not HEALTH_LOG.exists():
        raise HTTPException(status_code=503, detail=f"Health log not found at {HEALTH_LOG}")

    lines = HEALTH_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    entries = []
    for line in reversed(lines):
        if len(entries) >= limit:
            break
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    return {"count": len(entries), "entries": list(reversed(entries))}


@app.get("/health/hourly")
def health_hourly(hours: int = Query(48, ge=1, le=MAX_HOURLY)):
    """One item per hour, oldest first. Hours without data have health null."""
    try:
        stored = json.loads(HOURLY_FILE.read_text(encoding="utf-8"))["hours"]
    except FileNotFoundError:
        stored = {}
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(status_code=503, detail="Hourly history can't be read")

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    items = []
    for back in range(hours - 1, -1, -1):
        key = (now - timedelta(hours=back)).strftime("%Y-%m-%dT%H:00:00Z")
        counts = stored.get(key) or {}
        worst = next((x for x in HEALTH_WORST_FIRST if counts.get(x)), None)
        items.append({"hour": key, "health": worst, "checks": counts})
    return {"hours": items}


@app.get("/peers")
def peers():
    try:
        age = max(0, int(time.time() - PEERS_FILE.stat().st_mtime))
        report = json.loads(PEERS_FILE.read_text(encoding="utf-8"))
        rows = report["connected"] + report["recent"]
    except FileNotFoundError:
        raise HTTPException(status_code=503, detail="No peer data yet")
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(status_code=503, detail="Peer data can't be read")

    if not SHOW_PEER_IPS:
        for row in rows:
            row["address"] = mask_address(row.get("address"))
            if "reason" in row:
                row["reason"] = mask_text(row["reason"])
    report["addresses_masked"] = not SHOW_PEER_IPS
    report["age_seconds"] = age
    report["is_stale"] = age > STALE_AFTER_SECONDS
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@app.get("/debug/last-entries")
def debug_last_entries(count: int = Query(5, ge=1, le=MAX_DEBUG_COUNT)):
    if not HEALTH_LOG.exists():
        raise HTTPException(status_code=503, detail=f"Health log not found at {HEALTH_LOG}")

    lines = HEALTH_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    entries = []
    for line in reversed(lines[-count:]):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            peers = data.get("peers", {})
            entries.append({
                "timestamp": data.get("timestamp"),
                "overall_health": data.get("overall_health"),
                "service_state": data.get("service", {}).get("active_state"),
                "invocation_id": data.get("service", {}).get("invocation_id"),
                "network": data.get("node", {}).get("network"),
                "peers_count": peers.get("active_count", peers.get("peers_estimate")),
                "staking": (data.get("staking") or {}).get("state"),
                "errors": data.get("errors"),
                "versions": data.get("versions"),
            })
        except json.JSONDecodeError:
            entries.append({"error": "malformed", "line": line[:100]})

    return {"total_lines": len(lines), "last_entries": list(reversed(entries))}


if __name__ == "__main__":
    uvicorn.run("health_api:app", host=API_HOST, port=API_PORT, log_level="info", reload=False)
