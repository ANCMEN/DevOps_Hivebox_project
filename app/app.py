"""HiveBox: average temperature API built on top of openSenseMap.

Works at every phase of the project:
- no VALKEY_HOST  -> in-memory cache
- no MINIO_ENDPOINT -> storage disabled (/store returns 501, /readyz ignores it)
"""
import io
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, Response, jsonify
from prometheus_client import (CONTENT_TYPE_LATEST, Counter, Gauge, Histogram,
                               generate_latest)

VERSION = os.getenv("APP_VERSION", "v0.0.1")
OSM_API = os.getenv("OSM_API", "https://api.opensensemap.org")
SENSEBOX_IDS = [
    s.strip()
    for s in os.getenv(
        "SENSEBOX_IDS",
        "5eba5fbad46fb8001b799786,5c21ff8f919bf8001adf2488,5ade1acf223bd80019a1011c",
    ).split(",")
    if s.strip()
]
MAX_AGE = timedelta(hours=1)  # ignore measurements older than this
CYCLE = int(os.getenv("CYCLE_SECONDS", "300"))  # cache/store cycle, 5 min

VALKEY_HOST = os.getenv("VALKEY_HOST")
VALKEY_PORT = int(os.getenv("VALKEY_PORT", "6379"))
CACHE_KEY = "hivebox:temperature"

MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT")  # e.g. minio:9000
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "hivebox")
MINIO_SECURE = os.getenv("MINIO_SECURE", "false").lower() == "true"
LATEST_OBJECT = "latest.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hivebox")

# ---- Prometheus custom metrics (default process/python metrics come for free)
REQUESTS = Counter("hivebox_http_requests_total", "HTTP requests", ["endpoint"])
FETCH_TIME = Histogram("hivebox_sensebox_fetch_seconds", "openSenseMap fetch time")
CACHE_REFRESH = Counter("hivebox_cache_refresh_total", "Cache refreshes", ["result"])
STORE_WRITES = Counter("hivebox_store_writes_total", "Storage writes", ["result"])
BOXES_UP = Gauge("hivebox_sensebox_accessible", "Accessible senseBoxes in last fetch")
AVG_TEMP = Gauge("hivebox_average_temperature_celsius", "Last computed average")

app = Flask(__name__)

_memory_cache = {}
_valkey = None  # pylint: disable=invalid-name
_minio = None  # pylint: disable=invalid-name


# ---------------------------------------------------------------- backends
def get_valkey():
    """Return a Valkey/Redis client or None if not configured."""
    global _valkey  # pylint: disable=global-statement
    if not VALKEY_HOST:
        return None
    if _valkey is None:
        import redis  # pylint: disable=import-outside-toplevel
        _valkey = redis.Redis(host=VALKEY_HOST, port=VALKEY_PORT, socket_timeout=3)
    return _valkey


def get_minio():
    """Return a MinIO client (bucket ensured) or None if not configured."""
    global _minio  # pylint: disable=global-statement
    if not MINIO_ENDPOINT:
        return None
    if _minio is None:
        from minio import Minio  # pylint: disable=import-outside-toplevel
        client = Minio(MINIO_ENDPOINT, access_key=MINIO_ACCESS_KEY,
                       secret_key=MINIO_SECRET_KEY, secure=MINIO_SECURE)
        if not client.bucket_exists(MINIO_BUCKET):
            client.make_bucket(MINIO_BUCKET)
        _minio = client
    return _minio


# ---------------------------------------------------------------- core logic
def status_for(avg):
    """Map an average temperature to a human status."""
    if avg is None:
        return "Unknown"
    if avg <= 10:
        return "Too Cold"
    if avg >= 37:
        return "Too Hot"
    return "Good"


def _temperature_from_box(box):
    """Extract a fresh temperature value from one senseBox payload."""
    now = datetime.now(timezone.utc)
    for sensor in box.get("sensors", []):
        title = (sensor.get("title") or "").lower()
        if sensor.get("unit") != "°C" and "temp" not in title:
            continue
        last = sensor.get("lastMeasurement") or {}
        try:
            created = datetime.fromisoformat(last["createdAt"].replace("Z", "+00:00"))
            if now - created <= MAX_AGE:
                return float(last["value"])
        except (KeyError, ValueError, TypeError):
            continue
    return None


def fetch_data():
    """Fetch all senseBoxes and compute the average temperature."""
    values, accessible = [], 0
    with FETCH_TIME.time():
        for box_id in SENSEBOX_IDS:
            try:
                resp = requests.get(f"{OSM_API}/boxes/{box_id}",
                                    params={"format": "json"}, timeout=10)
                resp.raise_for_status()
                accessible += 1
                value = _temperature_from_box(resp.json())
                if value is not None:
                    values.append(value)
            except requests.RequestException as err:
                log.warning("senseBox %s unavailable: %s", box_id, err)
    avg = round(sum(values) / len(values), 2) if values else None
    BOXES_UP.set(accessible)
    if avg is not None:
        AVG_TEMP.set(avg)
    return {
        "average_temperature": avg,
        "status": status_for(avg),
        "boxes_total": len(SENSEBOX_IDS),
        "boxes_accessible": accessible,
        "boxes_with_fresh_data": len(values),
        "fetched_at": time.time(),
    }


def cache_set(data):
    """Write data to Valkey (or memory)."""
    payload = json.dumps(data)
    client = get_valkey()
    if client:
        client.set(CACHE_KEY, payload)
    else:
        _memory_cache[CACHE_KEY] = payload


def cache_get():
    """Read data from Valkey (or memory); None if empty."""
    client = get_valkey()
    raw = client.get(CACHE_KEY) if client else _memory_cache.get(CACHE_KEY)
    return json.loads(raw) if raw else None


def refresh_cache():
    """Fetch fresh data and put it into the cache."""
    try:
        data = fetch_data()
        cache_set(data)
        CACHE_REFRESH.labels("ok").inc()
        return data
    except Exception:  # pylint: disable=broad-except
        CACHE_REFRESH.labels("error").inc()
        log.exception("cache refresh failed")
        raise


def store_data():
    """Save a copy of the current data to MinIO."""
    client = get_minio()
    if client is None:
        return None
    data = cache_get() or fetch_data()
    body = json.dumps(data).encode()
    name = f"temperature-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    try:
        for obj in (name, LATEST_OBJECT):
            client.put_object(MINIO_BUCKET, obj, io.BytesIO(body), len(body),
                              content_type="application/json")
        STORE_WRITES.labels("ok").inc()
        return name
    except Exception:  # pylint: disable=broad-except
        STORE_WRITES.labels("error").inc()
        log.exception("store failed")
        raise


def _background_loop():
    """Every CYCLE seconds refresh cache and store a copy."""
    while True:
        try:
            refresh_cache()
            store_data()
        except Exception:  # pylint: disable=broad-except
            pass  # already logged and counted
        time.sleep(CYCLE)


def start_background():
    """Start the periodic cache/store thread (use ONE gunicorn worker)."""
    threading.Thread(target=_background_loop, daemon=True).start()


# ---------------------------------------------------------------- endpoints
@app.get("/version")
def version():
    """Return app version."""
    REQUESTS.labels("version").inc()
    return jsonify(version=VERSION)


@app.get("/temperature")
def temperature():
    """Return average temperature, refreshing stale cache first."""
    REQUESTS.labels("temperature").inc()
    data = None
    try:
        data = cache_get()
    except Exception:  # pylint: disable=broad-except
        log.exception("cache read failed")
    if data is None or time.time() - data["fetched_at"] > CYCLE:
        try:
            data = refresh_cache()
        except Exception:  # pylint: disable=broad-except
            return jsonify(error="temperature data unavailable"), 503
    return jsonify(average_temperature=data["average_temperature"],
                   status=data["status"], unit="°C",
                   boxes_with_fresh_data=data["boxes_with_fresh_data"])


@app.get("/cache")
def cache_now():
    """Force a cache refresh."""
    REQUESTS.labels("cache").inc()
    try:
        data = refresh_cache()
    except Exception:  # pylint: disable=broad-except
        return jsonify(error="cache refresh failed"), 503
    return jsonify(cached=True, fetched_at=data["fetched_at"])


@app.get("/store")
def store_now():
    """Force a copy into object storage."""
    REQUESTS.labels("store").inc()
    if get_minio() is None:
        return jsonify(error="storage not configured"), 501
    try:
        return jsonify(stored=store_data())
    except Exception:  # pylint: disable=broad-except
        return jsonify(error="store failed"), 503


@app.get("/metrics")
def metrics():
    """Prometheus metrics."""
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


@app.get("/readyz")
def readyz():
    """Readiness: boxes reachable, cache and store not stale."""
    REQUESTS.labels("readyz").inc()
    problems = []
    try:
        data = cache_get()
    except Exception:  # pylint: disable=broad-except
        data = None
    if data is None:
        problems.append("cache empty or unreachable")
    else:
        down = data["boxes_total"] - data["boxes_accessible"]
        if down >= data["boxes_total"] // 2 + 1:
            problems.append("too many senseBoxes unreachable")
        if time.time() - data["fetched_at"] > 2 * CYCLE:
            problems.append("cache stale")
    try:
        client = get_minio()
        if client:
            last = client.stat_object(MINIO_BUCKET, LATEST_OBJECT).last_modified
            if (datetime.now(timezone.utc) - last).total_seconds() > 2 * CYCLE:
                problems.append("store stale")
    except Exception:  # pylint: disable=broad-except
        problems.append("store unreachable or empty")
    if problems:
        return jsonify(ready=False, problems=problems), 503
    return jsonify(ready=True)


if "--version" in sys.argv:  # phase 2: print version and exit
    print(VERSION)
    sys.exit(0)

if os.getenv("DISABLE_BACKGROUND") != "1" and __name__ != "__main__":
    start_background()

if __name__ == "__main__":
    if os.getenv("DISABLE_BACKGROUND") != "1":
        start_background()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))  # nosec B104
