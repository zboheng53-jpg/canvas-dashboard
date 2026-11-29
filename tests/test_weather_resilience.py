"""Weather must survive a lossy upstream link instead of blanking the header.

The production upstream sits on a long-haul route that stalls for several
seconds in bursts, so a single short attempt used to surface "天气获取失败".
"""
import time

import requests

import app as dashboard_app
from operation_helpers import wait_weather


def _ok_response(code=0, temperature=26.5, humidity=89):
    class WeatherResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "current": {
                    "temperature_2m": temperature,
                    "relative_humidity_2m": humidity,
                    "weather_code": code,
                }
            }

    return WeatherResponse()


def _signed_in_client():
    client = dashboard_app.app.test_client()
    with client.session_transaction() as sess:
        sess["username"] = "alice"
    return client


def test_weather_retries_once_after_upstream_timeout(tmp_path, monkeypatch):
    dashboard_app._weather_cache.clear()
    calls = {"count": 0}

    def flaky_get(url, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise requests.Timeout("upstream stalled")
        return _ok_response()

    monkeypatch.setattr(dashboard_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app.requests, "get", flaky_get)
    dashboard_app.app.config.update(TESTING=True)

    with _signed_in_client() as client:
        body = wait_weather(client).get_json()

    assert calls["count"] == 2
    assert body["ok"] is True
    assert body["temperature"] == 26.5
    assert body["weather_desc"] == "晴天"


def test_weather_keeps_last_good_payload_when_upstream_stays_down(tmp_path, monkeypatch):
    dashboard_app._weather_cache.clear()
    last_good = {
        "ok": True, "temperature": 21.0, "humidity": 50, "campus": "siping",
        "campus_name": "四平路校区", "weather_code": 0,
        "weather_desc": "晴天", "weather_emoji": "\u2600\ufe0f",
    }
    dashboard_app._weather_cache["siping"] = {
        "data": last_good,
        "cached_at": time.time() - dashboard_app.WEATHER_CACHE_TTL_SECONDS - 1,
    }

    def unreachable_get(url, **_kwargs):
        raise requests.ConnectionError("unreachable")

    monkeypatch.setattr(dashboard_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app.requests, "get", unreachable_get)
    dashboard_app.app.config.update(TESTING=True)

    with _signed_in_client() as client:
        body = wait_weather(client).get_json()

    assert body["ok"] is True
    assert body["temperature"] == 21.0
    assert dashboard_app._weather_cache["siping"]["retry_at"] > time.time()


def test_weather_upstream_error_body_is_not_cached(tmp_path, monkeypatch):
    dashboard_app._weather_cache.clear()

    class ErrorResponse:
        status_code = 503

        def raise_for_status(self):
            raise requests.HTTPError("503 Server Error")

        def json(self):
            return {"error": True, "reason": "service unavailable"}

    monkeypatch.setattr(dashboard_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app.requests, "get", lambda *args, **kwargs: ErrorResponse())
    dashboard_app.app.config.update(TESTING=True)

    with _signed_in_client() as client:
        body = wait_weather(client).get_json()

    assert body["ok"] is False
    assert dashboard_app._weather_cache.get("siping", {}).get("data") is None
