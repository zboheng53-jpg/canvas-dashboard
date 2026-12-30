"""Tests for GET /api/bootstrap aggregation, ETag/304, shared reads, and app.py Phase 1 cleanup."""
from __future__ import annotations

import time
from datetime import datetime, timedelta
import sys
from collections import Counter
from pathlib import Path
import pytest

import agent_refresh
import app as dashboard_app
import auth
import dashboard_preferences
import haoke_client
import platform_sync
import project_store
import recurring_todo_store
import tag_store
import zhihuishu_store
from external_subtasks import save_subtasks
from storage import read_json_file, write_json_file
from user_paths import user_dir


def _authed_client(isolated_data, username="alice", password="strong-password"):
    dashboard_app.app.config["TESTING"] = True
    ok, err = auth.register(username, password)
    assert ok, err
    client = dashboard_app.app.test_client()
    account_id, session_version = auth.session_identity(username)
    with client.session_transaction() as sess:
        sess["username"] = username
        sess["account_id"] = account_id
        sess["session_version"] = session_version
        sess["_csrf_token"] = "test-csrf-token"
    return client


def _csrf_headers():
    return {"X-CSRF-Token": "test-csrf-token"}


def test_bootstrap_requires_login(isolated_data):
    dashboard_app.app.config["TESTING"] = True
    client = dashboard_app.app.test_client()
    resp = client.get("/api/bootstrap")
    assert resp.status_code == 401
    assert resp.get_json()["ok"] is False


def test_bootstrap_returns_full_payload_and_reauth_platforms(isolated_data, monkeypatch):
    client = _authed_client(isolated_data, "bootuser")
    monkeypatch.setattr(dashboard_app, "_weather_cache", {
        "siping": {
            "data": {
                "ok": True,
                "temperature": 24,
                "humidity": 60,
                "campus": "siping",
                "campus_name": "四平路校区",
                "weather_code": 0,
                "weather_desc": "晴天",
                "weather_emoji": "☀️",
            },
            "cached_at": time.time(),
        }
    })

    # Seed tag, custom todo, recurring todo, project/track + step, and platform state
    tag = tag_store.create_tag("bootuser", "科研", "emerald")
    resp_create = client.post(
        "/api/custom/todos",
        json={"text": "首屏测试待办", "due_date": "2026-07-10", "tag_id": tag["id"]},
        headers=_csrf_headers(),
    )
    assert resp_create.status_code == 200
    resp_rec = client.post(
        "/api/recurring-todos",
        json={
            "title": "每周例会",
            "interval_weeks": 1,
            "first_due_date": "2026-07-01",
        },
        headers=_csrf_headers(),
    )
    assert resp_rec.status_code in (200, 201)
    track = project_store.create_track("bootuser", {"name": "毕业设计", "due_date": "2026-08-01"})
    project_store.create_task("bootuser", track["id"], {"name": "文献调研", "due_date": "2026-07-15"})
    platform_sync.record_result(
        "bootuser",
        "haoke",
        ok=False,
        has_cache=False,
        error_code="needs_reauth",
        error_message="登录已过期",
        needs_reauth=True,
    )
    zhihuishu_store.save_status("bootuser", {"session": "need_relogin", "last_error": "需重新登录"})
    save_subtasks("bootuser", "canvas", "c1", [{"id": 1, "text": "子步骤", "done": False}])

    resp = client.get("/api/bootstrap?campus=siping")
    assert resp.status_code == 200
    assert "ETag" in resp.headers
    assert resp.headers["ETag"].startswith('W/"')

    data = resp.get_json()
    assert data["ok"] is True
    assert data["today_shanghai"]
    assert data["clock"]["date"] == data["today_shanghai"]
    assert data["term"]["ok"] is True
    assert data["weather"]["ok"] is True
    assert data["weather"]["temperature"] == 24
    assert isinstance(data["preferences"]["visible_todo_sources"], list)
    assert any(t["name"] == "科研" for t in data["tags"])
    assert any(t["text"] == "首屏测试待办" for t in data["custom_todos"]["data"])
    assert any(s["title"] == "每周例会" for s in data["recurring_todos"])
    assert data["projects"]["overview"]["active_track_count"] == 1
    assert any(item["title"] == "文献调研" for item in data["projects"]["todos"])
    assert data["schedule_today"]["date"] == data["today_shanghai"]
    assert len(data["agenda"]["days"]) == 14
    assert set(data["platforms"].keys()) == {
        "canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"
    }
    assert "haoke" in data["reauth_platforms"]
    assert "zhihuishu" in data["reauth_platforms"]

    compact = client.get("/api/bootstrap?campus=siping&view=overview", headers={"If-None-Match": resp.headers["ETag"]})
    assert compact.status_code == 200 and compact.headers["ETag"] != resp.headers["ETag"]
    overview = compact.get_json()
    assert len(overview["agenda"]["days"]) == 2
    assert [day["timed"] for day in overview["agenda"]["days"]] == [day["timed"] for day in data["agenda"]["days"][:2]]
    assert overview["custom_todos"] == data["custom_todos"]
    assert overview["projects"]["todos"] == data["projects"]["todos"]
    assert overview["projects"]["overview"]["active_tracks"][0]["next_tasks"][0]["title"] == "文献调研"
    assert "tracks" not in overview["projects"] and "recurring_todos" not in overview
    assert client.get("/api/bootstrap?campus=siping&view=overview", headers={"If-None-Match": compact.headers["ETag"]}).status_code == 304


def test_bootstrap_queues_retry_for_stale_connected_platform(isolated_data, monkeypatch):
    client = _authed_client(isolated_data, "staleuser")
    account_dir = user_dir("staleuser")
    old = (datetime.now(platform_sync.CST) - timedelta(hours=7)).isoformat()
    write_json_file(account_dir / "canvas_cache.json", [])
    platform_sync.mark_connected("staleuser", "canvas")
    platform_sync.record_result("staleuser", "canvas", ok=True, has_cache=True)

    def age_complete_sync(status):
        status.update({
            "sync_state": "complete_success",
            "data_state": "fresh",
            "last_attempt_at": old,
            "last_success_at": old,
            "last_complete_sync_at": old,
        })
        return status

    platform_sync.update("staleuser", "canvas", age_complete_sync)
    monkeypatch.setattr(dashboard_app, "has_feed_url", lambda username: username == "staleuser")
    monkeypatch.setattr(dashboard_app, "_weather_cache", {
        "siping": {"data": {"ok": True}, "cached_at": time.time()}
    })
    calls = []

    def request_refresh(username, sources=None, status_snapshot=None):
        calls.append((username, sources))
        return {
            "triggered": ["canvas"],
            "skipped_cooldown": [],
            "offline_or_unconfigured": [],
            "worker_managed": [],
        }

    monkeypatch.setattr(agent_refresh, "request_refresh", request_refresh)
    response = client.get("/api/bootstrap?campus=siping")

    assert response.status_code == 200
    assert calls == [("staleuser", ["canvas"])]
    assert response.get_json()["refresh_check"]["triggered"] == ["canvas"]
    assert response.get_json()["platforms"]["canvas"]["refreshing"] is True
    assert response.get_json()["platforms"]["canvas"]["sync"]["refreshing"] is True


def test_overview_reads_each_personal_store_once(isolated_data, monkeypatch):
    client = _authed_client(isolated_data)
    monkeypatch.setattr(dashboard_app, "_weather_cache", {"siping": {"data": {"ok": True}, "cached_at": time.time()}})
    track = project_store.create_track("alice", {"name": "测试主线"})
    project_store.create_task("alice", track["id"], {"name": "保留下一步"})
    recurring_todo_store.create_series("alice", {"title": "周期任务", "first_due_date": "2026-07-01"})
    files = {"projects.json", "custom_todos.json", "custom_tags.json", "recurring_todos.json"}
    reads = Counter()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code is read_json_file.__code__:
            name = Path(frame.f_locals["path"]).name
            if name in files:
                reads[name] += 1

    previous_profiler = sys.getprofile()
    sys.setprofile(profile)
    try:
        response = client.get("/api/bootstrap?view=overview")
    finally:
        sys.setprofile(previous_profiler)

    assert response.status_code == 200
    assert reads == dict.fromkeys(files, 1)
    assert response.get_json()["projects"]["overview"]["active_tracks"][0]["next_tasks"][0]["title"] == "保留下一步"


def test_bootstrap_invalid_campus_returns_400(isolated_data):
    client = _authed_client(isolated_data, "campususer")
    resp = client.get("/api/bootstrap?campus=invalid_campus")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "weather_campus_invalid"


def test_bootstrap_weather_is_non_blocking(isolated_data, monkeypatch):
    client = _authed_client(isolated_data, "weatheruser")
    monkeypatch.setattr(dashboard_app, "_weather_cache", {})
    submitted = []

    def fake_submit(username, platform, fn, **kwargs):
        submitted.append((username, platform, kwargs))
        return True

    monkeypatch.setattr(dashboard_app.http_sync, "submit_http_sync", fake_submit)
    monkeypatch.setattr(dashboard_app.http_sync, "is_refreshing", lambda *a, **kw: True)

    resp = client.get("/api/bootstrap?campus=jiading")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["weather"]["ok"] is False
    assert payload["weather"]["pending"] is True
    assert len(submitted) == 1
    assert submitted[0][1] == "weather"


def test_bootstrap_etag_304_and_invalidation_on_mutations(isolated_data, monkeypatch):
    client = _authed_client(isolated_data, "etaguser")
    monkeypatch.setattr(dashboard_app, "_weather_cache", {
        "siping": {"data": {"ok": True, "temperature": 25, "humidity": 50, "campus": "siping",
                            "campus_name": "四平路校区", "weather_code": 0, "weather_desc": "晴天",
                            "weather_emoji": "☀️"}, "cached_at": time.time()}
    })

    r1 = client.get("/api/bootstrap?campus=siping")
    assert r1.status_code == 200
    etag1 = r1.headers["ETag"]
    assert etag1.startswith('W/"')

    # Exact If-None-Match hit -> 304
    r2 = client.get("/api/bootstrap?campus=siping", headers={"If-None-Match": etag1})
    assert r2.status_code == 304
    assert r2.headers["ETag"] == etag1
    assert r2.data == b""

    # Multi-value If-None-Match hit -> 304
    r3 = client.get("/api/bootstrap?campus=siping", headers={"If-None-Match": f'W/"other", {etag1}'})
    assert r3.status_code == 304

    # Different campus -> different ETag -> 200
    r_campus = client.get("/api/bootstrap?campus=jiading", headers={"If-None-Match": etag1})
    assert r_campus.status_code == 200
    assert r_campus.headers["ETag"] != etag1

    # Mutation 1: create custom todo -> ETag immediately changes
    client.post("/api/custom/todos", json={"text": "新待办"}, headers=_csrf_headers())
    r4 = client.get("/api/bootstrap?campus=siping", headers={"If-None-Match": etag1})
    assert r4.status_code == 200
    etag2 = r4.headers["ETag"]
    assert etag2 != etag1
    assert any(item["text"] == "新待办" for item in r4.get_json()["custom_todos"]["data"])

    # Mutation 2: update preferences -> ETag immediately changes
    client.put(
        "/api/dashboard/preferences",
        json={"completed_retention_days": 14},
        headers=_csrf_headers(),
    )
    r5 = client.get("/api/bootstrap?campus=siping", headers={"If-None-Match": etag2})
    assert r5.status_code == 200
    etag3 = r5.headers["ETag"]
    assert etag3 != etag2
    assert r5.get_json()["preferences"]["completed_retention_days"] == 14

    # Mutation 3: update platform state -> ETag immediately changes
    client.post(
        "/api/canvas/state",
        json={"action": "highlight", "id": "canvas:assignment:1"},
        headers=_csrf_headers(),
    )
    r6 = client.get("/api/bootstrap?campus=siping", headers={"If-None-Match": etag3})
    assert r6.status_code == 200
    assert r6.headers["ETag"] != etag3


def test_bootstrap_shares_preferences_sync_and_subtasks_reads(isolated_data, monkeypatch):
    client = _authed_client(isolated_data, "shareduser")
    monkeypatch.setattr(dashboard_app, "_weather_cache", {
        "siping": {"data": {"ok": True, "temperature": 25, "humidity": 50, "campus": "siping",
                            "campus_name": "四平路校区", "weather_code": 0, "weather_desc": "晴天",
                            "weather_emoji": "☀️"}, "cached_at": time.time()}
    })

    counts = {"preferences": 0, "platform_sync": 0, "external_subtasks": 0}
    orig_read = read_json_file

    def counting_read(path, default=None):
        name = getattr(path, "name", "")
        if name == "dashboard_preferences.json":
            counts["preferences"] += 1
        elif name == "platform_sync_status.json":
            counts["platform_sync"] += 1
        elif name == "external_subtasks.json":
            counts["external_subtasks"] += 1
        return orig_read(path, default)

    import routes.bootstrap as bootstrap_routes
    monkeypatch.setattr(dashboard_preferences, "read_json_file", counting_read)
    monkeypatch.setattr(platform_sync, "read_json_file", counting_read)
    monkeypatch.setattr(bootstrap_routes, "read_json_file", counting_read)

    resp = client.get("/api/bootstrap?campus=siping")
    assert resp.status_code == 200
    assert counts["preferences"] == 1
    assert counts["external_subtasks"] == 1
    # platform_sync_status.json is read once directly in bootstrap (and not 6x for each platform)
    assert counts["platform_sync"] == 1


def test_app_templates_auto_reload_disabled_by_default():
    if not dashboard_app.app.debug:
        assert dashboard_app.app.config["TEMPLATES_AUTO_RELOAD"] is False


def test_account_delete_clears_haoke_token_cache(isolated_data):
    client = _authed_client(isolated_data, "delhaoke", "strong-password")
    haoke_client._token_cache["delhaoke"] = {"token": "secret-token", "ts": time.time()}
    haoke_client._token_cache["otheruser"] = {"token": "other-token", "ts": time.time()}
    try:
        resp = client.delete(
            "/api/account",
            json={"password": "strong-password", "confirmation": auth.DELETE_CONFIRMATION},
            headers=_csrf_headers(),
        )
        assert resp.status_code == 200
        assert resp.get_json()["ok"] is True
        assert "delhaoke" not in haoke_client._token_cache
        assert "otheruser" in haoke_client._token_cache
    finally:
        haoke_client._token_cache.pop("delhaoke", None)
        haoke_client._token_cache.pop("otheruser", None)


def test_browser_first_screen_uses_single_bootstrap_request(live_app, browser, monkeypatch):
    # Ensure authoring JS is served even if a checkout has a stale built/manifest.json.
    monkeypatch.setattr(dashboard_app, "_asset_manifest", {})
    page = browser.new_page()
    api_requests = []
    page.on(
        "request",
        lambda req: api_requests.append(req.url) if "/api/" in req.url else None,
    )

    page.goto(f"{live_app}/register")
    page.fill("#register-username", "bootbrowser")
    page.fill("#register-password", "strong-password")
    page.click("#register-form button")
    page.wait_for_url(f"{live_app}/")
    page.wait_for_function("Object.values(platformRequests).every(count => count === 0)")
    page.wait_for_function("document.getElementById('term-info')?.textContent?.trim()?.length > 0")

    # Clear registration request and reload to measure clean first-screen boot requests
    api_requests.clear()
    page.reload()
    page.wait_for_function("Object.values(platformRequests).every(count => count === 0)")
    page.wait_for_function("document.getElementById('term-info')?.textContent?.trim()?.length > 0")

    paths = [url.split("/api/", 1)[1].split("?", 1)[0] for url in api_requests]
    assert paths.count("bootstrap") == 1
    # Legacy first-screen endpoints should NOT be called on clean boot
    for legacy in (
        "clock",
        "term",
        "tags",
        "custom/todos",
        "dashboard/preferences",
        "agenda",
        "tracks/overview",
        "projects/todos",
        "canvas/todos",
        "haoke/todos",
        "zhixuemeng/todos",
        "zhihuishu/todos",
        "ketangpai/todos",
        "tongjioj/todos",
        "session/activity",
        "apple-calendar/subscription",
    ):
        assert legacy not in paths, f"Unexpected legacy first-screen request: /api/{legacy} (all={paths})"

    with page.expect_response("**/api/apple-calendar/subscription"):
        page.evaluate("() => switchDashboardView('calendar')")
    assert sum("/api/apple-calendar/subscription" in url for url in api_requests) == 1


def test_needs_reauth_overrides_saved_credentials_in_bootstrap_and_platform_api(isolated_data):
    client = _authed_client(isolated_data, username="reauthprec")
    haoke_client.save_credentials("reauthprec", "2450001", "secret-pass")
    platform_sync.record_result(
        "reauthprec",
        "haoke",
        ok=False,
        has_cache=False,
        error_code="needs_reauth",
        error_message="好课会话已过期",
        needs_reauth=True,
    )

    boot = client.get("/api/bootstrap").get_json()
    assert boot["ok"] is True
    assert "haoke" in boot["reauth_platforms"]
    assert boot["platforms"]["haoke"]["sync"]["connection_state"] == "needs_reauth"

    haoke_resp = client.get("/api/haoke/todos").get_json()
    assert haoke_resp["sync"]["connection_state"] == "needs_reauth"
