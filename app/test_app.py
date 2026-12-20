"""Unit tests for HiveBox. No network: openSenseMap calls are mocked."""
# pylint: disable=missing-function-docstring
import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

import app as hivebox


@pytest.fixture(autouse=True)
def clean_cache():
    """Every test starts with an empty in-memory cache."""
    hivebox._memory_cache.clear()  # pylint: disable=protected-access
    yield
    hivebox._memory_cache.clear()  # pylint: disable=protected-access


@pytest.fixture(name="client")
def client_fixture():
    """Flask test client."""
    return hivebox.app.test_client()


def make_data(avg=20.0, age=0, accessible=3, total=3):
    """Build a fake cached payload."""
    return {
        "average_temperature": avg,
        "status": hivebox.status_for(avg),
        "boxes_total": total,
        "boxes_accessible": accessible,
        "boxes_with_fresh_data": accessible,
        "fetched_at": time.time() - age,
    }


def iso(minutes_ago):
    """ISO timestamp like openSenseMap returns."""
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ---------------------------------------------------------------- status_for
@pytest.mark.parametrize("value, expected", [
    (-5, "Too Cold"),
    (10, "Too Cold"),
    (11, "Good"),
    (25, "Good"),
    (36, "Good"),
    (37, "Too Hot"),
    (45, "Too Hot"),
    (None, "Unknown"),
])
def test_status_for(value, expected):
    assert hivebox.status_for(value) == expected


# ------------------------------------------------- parsing one senseBox
def test_box_fresh_temperature_is_used():
    box = {"sensors": [{"title": "Temperatur", "unit": "°C",
                        "lastMeasurement": {"value": "21.5", "createdAt": iso(5)}}]}
    assert hivebox._temperature_from_box(box) == 21.5  # pylint: disable=protected-access


def test_box_old_measurement_is_ignored():
    box = {"sensors": [{"title": "Temperatur", "unit": "°C",
                        "lastMeasurement": {"value": "21.5", "createdAt": iso(120)}}]}
    assert hivebox._temperature_from_box(box) is None  # pylint: disable=protected-access


def test_box_non_temperature_sensor_is_ignored():
    box = {"sensors": [{"title": "PM2.5", "unit": "µg/m³",
                        "lastMeasurement": {"value": "8", "createdAt": iso(1)}}]}
    assert hivebox._temperature_from_box(box) is None  # pylint: disable=protected-access


def test_box_broken_data_does_not_crash():
    box = {"sensors": [{"title": "Temperatur", "unit": "°C", "lastMeasurement": None}]}
    assert hivebox._temperature_from_box(box) is None  # pylint: disable=protected-access


# ---------------------------------------------------------------- endpoints
def test_version(client):
    resp = client.get("/version")
    assert resp.status_code == 200
    assert resp.get_json() == {"version": hivebox.VERSION}


def test_temperature_fetches_when_cache_empty(client, monkeypatch):
    monkeypatch.setattr(hivebox, "fetch_data", lambda: make_data(avg=22.0))
    resp = client.get("/temperature")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["average_temperature"] == 22.0
    assert body["status"] == "Good"


def test_temperature_uses_fresh_cache(client, monkeypatch):
    hivebox.cache_set(make_data(avg=5.0))

    def must_not_be_called():
        raise AssertionError("fetch_data should not be called, cache is fresh")

    monkeypatch.setattr(hivebox, "fetch_data", must_not_be_called)
    resp = client.get("/temperature")
    assert resp.get_json()["status"] == "Too Cold"


def test_temperature_refreshes_stale_cache(client, monkeypatch):
    hivebox.cache_set(make_data(avg=5.0, age=hivebox.CYCLE + 60))
    monkeypatch.setattr(hivebox, "fetch_data", lambda: make_data(avg=40.0))
    resp = client.get("/temperature")
    assert resp.get_json()["status"] == "Too Hot"


def test_temperature_503_when_upstream_fails(client, monkeypatch):
    def boom():
        raise requests.ConnectionError("no network")

    monkeypatch.setattr(hivebox, "fetch_data", boom)
    assert client.get("/temperature").status_code == 503


def test_cache_endpoint_refreshes(client, monkeypatch):
    monkeypatch.setattr(hivebox, "fetch_data", make_data)
    resp = client.get("/cache")
    assert resp.status_code == 200
    assert hivebox.cache_get() is not None


def test_store_not_configured(client):
    assert client.get("/store").status_code == 501


def test_metrics_exposes_custom_metrics(client):
    client.get("/version")
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert b"hivebox_http_requests_total" in resp.data


# ------------------------------------------------------------------ readyz
def test_readyz_not_ready_when_cache_empty(client):
    assert client.get("/readyz").status_code == 503


def test_readyz_ready_with_fresh_cache(client):
    hivebox.cache_set(make_data())
    assert client.get("/readyz").status_code == 200


def test_readyz_not_ready_when_cache_stale(client):
    hivebox.cache_set(make_data(age=2 * hivebox.CYCLE + 60))
    resp = client.get("/readyz")
    assert resp.status_code == 503
    assert "cache stale" in resp.get_json()["problems"]


def test_readyz_not_ready_when_most_boxes_down(client):
    hivebox.cache_set(make_data(accessible=1, total=3))  # 2 of 3 down = 50%+1
    assert client.get("/readyz").status_code == 503


def test_readyz_ok_when_minority_of_boxes_down(client):
    hivebox.cache_set(make_data(accessible=2, total=3))  # 1 of 3 down
    assert client.get("/readyz").status_code == 200
