from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from threading import Event
from unittest.mock import Mock

import pytest

import haoke_client
import http_sync
import ketangpai_client
import login_capacity
import platform_sync
import tongji_oj_client
import user_paths
import zhihuishu_browser
import zhihuishu_store
import zhihuishu_worker
import zhixuemeng_client
from storage import read_json_file, write_json_file
from platforms.base import merge_platform_items_with_retention
from test_action_workspace import workspace


def _response(payload, status=200):
    response = Mock(status_code=status)
    response.json.return_value = payload
    return response


def test_haoke_partial_sync_preserves_old_course_without_restamping(isolated_data, monkeypatch):
    import auth

    auth.register("alice", "password1")
    folder = user_paths.user_dir("alice")
    old = {"id": 7, "course": "旧班级", "title": "旧作业", "missing_streak": 4,
           "last_seen_at": "2000-01-01T01:00:00Z", "remote_status": "submitted"}
    cache = folder / "haoke_cache.json"
    write_json_file(cache, [old])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    prior = platform_sync.get("alice", "haoke")["last_success_at"]
    monkeypatch.setattr(haoke_client, "has_credentials", lambda username: True)
    monkeypatch.setattr(haoke_client, "_get_token", lambda username: "test-token")
    monkeypatch.setattr(haoke_client, "_fetch_my_courses", lambda *args, **kw: [
        {"classId": "old", "className": "旧班级"}, {"classId": "new", "className": "新班级"},
    ])
    session = Mock()

    def course_response(url, json, timeout):
        if json["classId"] == "old":
            return _response({"code": 200, "data": {}})  # missing rows, not a valid empty list
        rows = [{"taskId": 8, "taskName": "新作业"}] if url.endswith("/listTask") else []
        return _response({"code": 200, "data": {"rowList": rows}})

    session.post.side_effect = course_response
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(session))
    result = haoke_client._run_background_refresh("alice")
    items = {item["id"]: item for item in read_json_file(cache, [])}
    assert result["sync_complete"] is False
    assert items[7] == old and items[8]["title"] == "新作业"
    status = platform_sync.get("alice", "haoke")
    assert status["last_success_at"] == prior and status["error_code"] == "sync_incomplete"

    before = cache.read_bytes()
    session.post.side_effect = None
    session.post.return_value = _response({"code": 500}, 503)
    assert haoke_client._run_background_refresh("alice")["cached"] is True
    assert cache.read_bytes() == before

    session.post.return_value = _response({"code": 200, "data": {"rowList": []}})
    assert haoke_client._run_background_refresh("alice")["cached"] is False
    assert {item["id"] for item in read_json_file(cache, [])} == {8}  # unfinished 8 is retained after a verified absence
    assert platform_sync.get("alice", "haoke")["error_code"] is None


def test_ketangpai_course_failures_differ_from_successful_empty_pages(isolated_data, monkeypatch):
    monkeypatch.setattr(ketangpai_client, "_get_token", lambda username: "test-token")
    monkeypatch.setattr(ketangpai_client, "_http_post", lambda *args, **kw: _response({"status": 1, "data": {}}))
    assert not ketangpai_client.fetch_courses("alice")["ok"]
    assert ketangpai_client._scan_course_content("token", "c1", "课程", 4) is None
    monkeypatch.setattr(ketangpai_client, "_http_post", lambda *args, **kw: _response({
        "status": 1, "data": {"lists": [], "pageTotal": 0},
    }))
    assert ketangpai_client.fetch_courses("alice") == {"ok": True, "courses": []}
    assert ketangpai_client._scan_course_content("token", "c1", "课程", 4) == []


def test_zhixuemeng_partial_scan_and_course_listing_failure_keep_cache(isolated_data, monkeypatch):
    monkeypatch.setattr(zhixuemeng_client, "_get_token", lambda username: "test-token")
    monkeypatch.setattr(zhixuemeng_client, "_get_zxm_username", lambda username: "student")
    folder = user_paths.user_dir("alice")
    folder.mkdir(parents=True, exist_ok=True)
    cache = folder / "zhixuemeng_cache.json"
    old = {"id": "zxm_old", "url": "courseCode=c2", "last_seen_at": "2000-01-01T01:00:00Z"}
    write_json_file(cache, {"_user": "student", "items": [old]})
    monkeypatch.setattr(zhixuemeng_client, "_http_get", lambda *args, **kw: _response({
        "success": True, "result": {"records": [{"courseCode": "c1"}, {"courseCode": "c2"}]},
    }))
    monkeypatch.setattr(zhixuemeng_client, "_scan_course", lambda token, course, session: (
        [{"id": "zxm_new", "url": "courseCode=c1"}] if course == "c1" else None
    ))
    result = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert not result["sync_complete"] and result["failed_courses"] == ["c2"]
    assert result["items"][1] == old

    before = cache.read_bytes()
    monkeypatch.setattr(zhixuemeng_client, "_http_get", lambda *args, **kw: _response({"success": True, "result": {}}))
    assert zhixuemeng_client.fetch_assignments("alice", force_fetch=True)["cached"] is True
    assert cache.read_bytes() == before


def test_failed_connection_stops_automatic_jobs_and_allows_deduplicated_manual_retry(isolated_data, monkeypatch):
    import auth

    auth.register("alice", "password1")
    platform_sync.record_result("alice", "canvas", ok=False, has_cache=True, needs_reauth=True)
    started, release, finished = Event(), Event(), Event()

    def fetch():
        started.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(http_sync, "_executor", executor)
        assert not http_sync.submit_http_sync("alice", "canvas", lambda: pytest.fail("expired automatic job"))
        try:
            assert http_sync.submit_http_sync("alice", "canvas", fetch, retry_reauth=True, on_finished=finished.set)
            assert started.wait(5)
            assert not http_sync.submit_http_sync("alice", "canvas", fetch, retry_reauth=True)
        finally:
            release.set()
        executor.submit(lambda: None).result(timeout=5)
        assert finished.is_set()
        platform_sync.mark_connected("alice", "canvas")
        assert http_sync.submit_http_sync("alice", "canvas", lambda: {"ok": True})


@pytest.mark.parametrize("source", ["zhixuemeng", "ketangpai"])
def test_legacy_cache_only_routes_ignore_refresh_flag(workspace, monkeypatch, source):
    client, _ = workspace
    import platform_http

    monkeypatch.setattr(platform_http, "start_refresh", Mock())
    response = client.get(f"/api/{source}/todos?cache_only=1&refresh=1")
    assert response.status_code == 200
    assert response.get_json()["sync"]["refreshing"] is False
    platform_http.start_refresh.assert_not_called()


def test_haoke_login_service_outage_keeps_stale_cache_without_reauth(isolated_data, monkeypatch):
    import auth

    auth.register("alice", "password1")
    folder = user_paths.user_dir("alice")
    cache = folder / "haoke_cache.json"
    write_json_file(cache, [{"id": 8, "title": "上次数据"}])
    monkeypatch.setattr(haoke_client, "has_credentials", lambda username: True)
    monkeypatch.setattr(haoke_client, "_get_credentials", lambda username: ("student", "test-password"))
    session = Mock()
    session.post.return_value = _response({"code": 503}, 503)
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(session))
    assert haoke_client._run_background_refresh("alice")["cached"] is True
    status = platform_sync.get("alice", "haoke")
    assert status["connection_state"] != "needs_reauth"
    assert status["data_state"] == "cached"


def test_zhihuishu_http_refresh_uses_no_browser_and_clear_blocks_old_writeback(workspace, monkeypatch):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "zhihuishu_status.json", {"session": "active"})  # legacy revision 0
    zhihuishu_store.save_cache("alice", [{"id": "old", "title": "旧作业"}])
    started, release = Event(), Event()
    browser = Mock()
    browser.load_api_session_meta.return_value = ({"session": "test"}, [{"course_id": "1"}])

    def fetch(cookies, course_meta):
        started.set()
        assert release.wait(5)
        return {"ok": True, "items": [{"id": "old-job", "title": "旧请求结果"}]}

    browser.fetch_assignments_via_api.side_effect = fetch
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)
    monkeypatch.setattr(login_capacity, "worker_browser_slot", lambda *args: pytest.fail("HTTP took a browser slot"))

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(zhihuishu_worker.run_scheduled_cycle, "alice", force_fetch=True)
        try:
            assert started.wait(5)
            assert not zhihuishu_worker.run_scheduled_cycle("alice", force_fetch=True)
            assert client.delete("/api/platform/zhihuishu/data", headers=headers).status_code == 200
        finally:
            release.set()
        assert future.result(timeout=5) is False
    assert not (folder / "zhihuishu_cache.json").exists()
    assert zhihuishu_store.load_status("alice")["session"] == "not_logged_in"
    assert platform_sync.get("alice", "zhihuishu")["connection_state"] == "unconfigured"
    browser.run_user_cycle.assert_not_called()


def test_zhihuishu_explicit_reconnect_checks_browser_even_with_cached_http_session(workspace, monkeypatch):
    client, _ = workspace
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "zhihuishu_status.json", {"session": "need_relogin", "connection_revision": 7})
    zhihuishu_store.save_cache("alice", [{"id": "saved", "title": "可信缓存"}])
    endpoint = client.get("/api/zhihuishu/todos").get_json()
    assert endpoint["data"][0]["id"] == "saved" and endpoint["sync"]["connection_state"] == "needs_reauth"
    bootstrap = client.get("/api/bootstrap").get_json()
    assert "zhihuishu" in bootstrap["reauth_platforms"]

    browser = Mock()
    browser.run_user_cycle.return_value = {"session_ok": True, "fetch_result": {"ok": False, "items": []}}
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)
    monkeypatch.setattr(login_capacity, "worker_browser_slot", lambda *args: nullcontext())
    assert zhihuishu_worker.run_scheduled_cycle("alice", force_fetch=True, verify_browser=True)
    browser.load_api_session_meta.assert_not_called()
    browser.run_user_cycle.assert_called_once()
    assert zhihuishu_store.load_status("alice")["connection_revision"] == 8
    assert zhihuishu_store.load_cache("alice")["items"][0]["id"] == "saved"
    assert platform_sync.get("alice", "zhihuishu")["error_code"] == "fetch_failed"


def test_zhihuishu_rechecks_course_roster_when_metadata_expires(isolated_data, monkeypatch):
    start = 1_000_000
    monkeypatch.setattr(zhihuishu_browser.time, "time", lambda: start)
    meta = [{"classId": "1"}]
    cookies = {"session": "test"}
    zhihuishu_browser.save_api_session_meta("alice", cookies, meta)
    assert zhihuishu_browser.load_api_session_meta("alice") == (cookies, meta)
    monkeypatch.setattr(zhihuishu_browser.time, "time", lambda: start + 24 * 60 * 60)
    assert zhihuishu_browser.load_api_session_meta("alice") == (None, [])


def test_queued_haoke_refresh_cannot_use_replaced_connection(isolated_data, monkeypatch):
    import auth

    auth.register("alice", "password1")
    haoke_client.save_credentials("alice", "student-a", "old-password")
    release = Event()
    fetch = Mock(return_value={"ok": True, "data": []})
    monkeypatch.setattr(haoke_client, "fetch_haoke_todos", fetch)
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(http_sync, "_executor", executor)
        executor.submit(release.wait, 5)
        try:
            assert haoke_client.start_background_refresh("alice")
            haoke_client.save_credentials("alice", "student-b", "new-password")
        finally:
            release.set()
        executor.submit(lambda: None).result(timeout=5)
    fetch.assert_not_called()
    assert not (user_paths.user_dir("alice") / "haoke_cache.json").exists()
    assert platform_sync.get("alice", "haoke")["last_attempt_at"] is None


def test_oj_unrecognized_page_and_missing_course_table_keep_verified_data(isolated_data, monkeypatch):
    monkeypatch.setattr(tongji_oj_client, "has_credentials", lambda username: True)
    folder = user_paths.user_dir("alice")
    folder.mkdir(parents=True, exist_ok=True)
    cache = folder / "tongjioj_cache.json"
    old = {"id": "old45", "title": "课程 45 的作业", "course_id": "45", "last_seen_at": "2000-01-01T00:00:00Z"}
    write_json_file(cache, {"items": [old], "courses": [{"id": "45", "name": "旧班级"}]})
    acquire = Mock(return_value=("<html><body>Service temporarily unavailable</body></html>", None))
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", acquire)
    before = cache.read_bytes()
    assert tongji_oj_client.fetch_assignments("alice", force_fetch=True)["cached"] is True
    assert cache.read_bytes() == before

    acquire.return_value = ("""
    <h2 data-id="45"><a>45: 旧班级</a></h2><div id="course45">加载失败</div>
    <h2 data-id="46"><a>46: 新班级</a></h2><div id="course46"><table>
      <tr><td>新作业</td><td>Default</td>
      <td><a href="/index.php/assignments/problems_list/590">2 problems</a></td>
      <td>1 submissions</td><td>100%</td><td></td><td>2099-12-01 10:30:00</td><td>Open</td></tr>
    </table></div>
    """, None)
    result = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert result["sync_complete"] is False
    saved = {item["id"]: item for item in read_json_file(cache, {})["items"]}
    assert saved["old45"] == old
    assert saved["tjoj_590"]["course_id"] == "46"


def test_retention_observes_shanghai_cutoff_local_override_and_last_seen_once():
    now = datetime.fromisoformat("2026-09-01T23:59:59+08:00")
    old = [
        {"id": "exact", "due_ts": "2026-08-02T00:00:00+08:00"},
        {"id": "all-day", "due_ts": "2026-08-02T00:00:00+08:00", "due_date_only": True},
        {"id": "extended", "due_ts": "2026-01-01"},
        {"id": "cleared", "due_ts": "2026-01-01", "last_seen_at": "2026-08-03T00:00:00+08:00"},
        {"id": "cleared", "due_ts": "2026-01-01", "last_seen_at": "2026-08-03T00:00:00+08:00"},
    ]
    states = {"extended": {"due_ts": "2026-09-02"}, "cleared": {"due_ts": None}}
    rows = merge_platform_items_with_retention(old, [], states, now)
    assert [item["id"] for item in rows] == ["all-day", "extended", "cleared"]
    assert all(item["missing_streak"] == 1 for item in rows)


@pytest.mark.parametrize("module, source", [(ketangpai_client, "ketangpai"), (zhixuemeng_client, "zhixuemeng")])
def test_silent_renewal_outage_does_not_mark_credentials_invalid(isolated_data, monkeypatch, module, source):
    folder = user_paths.user_dir("alice")
    folder.mkdir(parents=True, exist_ok=True)
    cache = folder / f"{source}_cache.json"
    write_json_file(cache, {"_user": "student", "items": [{"id": "saved"}]})
    monkeypatch.setattr(module, "_get_token", lambda username: "expired-token")
    monkeypatch.setattr(module, "_load_saved_credentials", lambda username: ("student", "test-password"))
    monkeypatch.setattr(module, "_fetch_assignments_live", lambda *args: (None, True))
    if source == "zhixuemeng":
        monkeypatch.setattr(module, "_get_zxm_username", lambda username: "student")
    monkeypatch.setattr(module.requests, "post", lambda *args, **kw: _response({}, 503))
    result = module.fetch_assignments("alice", force_fetch=True)
    assert result["cached"] is True and result["items"] == [{"id": "saved"}]
    assert result["code"] == "upstream_unavailable" and not result.get("needs_reauth")
