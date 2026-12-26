"""Phase 3 tests: 6-platform adapter unification, fail-closed, auto-reauth, and Zhihuishu API fast path."""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import haoke_client
import ketangpai_client
import platform_http
import platform_sync
import tongji_oj_client
import zhihuishu_browser
import zhihuishu_store
import zhihuishu_worker
import zhixuemeng_client
from storage import read_json_file, write_json_file


def _user_dir(root: Path):
    def resolve(username):
        path = root / "users" / username
        path.mkdir(parents=True, exist_ok=True)
        return path

    return resolve


def _fake_jwt(username: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"username": username}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


# =====================================================================
# 1. Haoke: fail-closed, auto-reauth, remote_status, item_type, 30d retention
# =====================================================================


def test_haoke_fetch_my_courses_fail_closed_raises_auth_and_api_errors(monkeypatch):
    resp_401 = MagicMock(status_code=401)
    resp_401.json.return_value = {"code": 401, "message": "token expired"}
    monkeypatch.setattr(haoke_client.requests, "post", lambda *a, **kw: resp_401)
    with pytest.raises(haoke_client.HaokeAuthError):
        haoke_client._fetch_my_courses("bad-tok")

    resp_500 = MagicMock(status_code=500)
    resp_500.json.return_value = {"code": 500, "message": "server error"}
    monkeypatch.setattr(haoke_client.requests, "post", lambda *a, **kw: resp_500)
    with pytest.raises(haoke_client.HaokeApiError):
        haoke_client._fetch_my_courses("tok")


def test_haoke_auth_error_retries_once_then_marks_needs_reauth_without_wiping_cache(tmp_path, monkeypatch):
    ud = _user_dir(tmp_path)
    monkeypatch.setattr(haoke_client, "user_dir", ud)
    monkeypatch.setattr(haoke_client, "has_credentials", lambda u: True)
    cache_file = ud("alice") / "haoke_cache.json"
    write_json_file(cache_file, [{"id": 101, "title": "Valid cached item"}])

    # Case A: Re-login succeeds on retry
    tokens = iter(["expired-tok", "fresh-tok"])
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: next(tokens))
    calls = []

    def fake_fetch(tok):
        calls.append(tok)
        if tok == "expired-tok":
            raise haoke_client.HaokeAuthError("expired")
        return [{"id": 202, "title": "Fresh item", "due_ts": "2099-01-01T12:00:00+08:00", "remote_status": "pending"}]

    monkeypatch.setattr(haoke_client, "_fetch_all_todos", fake_fetch)
    res = haoke_client.fetch_haoke_todos("alice", publish=True)
    assert res["ok"] is True
    assert res["cached"] is False
    assert calls == ["expired-tok", "fresh-tok"]
    assert any(i["id"] == 202 for i in res["data"])

    # Case B: Re-login fails -> needs_reauth, cache NOT wiped
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "still-bad" if len(calls) == 2 else None)
    monkeypatch.setattr(haoke_client, "_fetch_all_todos", lambda tok: (_ for _ in ()).throw(haoke_client.HaokeAuthError("expired")))
    res2 = haoke_client.fetch_haoke_todos("alice", publish=True)
    assert res2["code"] == "needs_reauth"
    assert res2["needs_reauth"] is True
    assert res2["cached"] is True
    assert any(i["id"] == 202 for i in read_json_file(cache_file, []))


def test_haoke_normalize_item_types_remote_status_and_30d_retention():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=haoke_client.CST)

    # All canonical item_types imported, including no-deadline notice/material/checkin
    checkin = haoke_client._normalize_task({"taskId": 1, "taskName": "签到", "taskType": 10, "isFinish": 1}, "C", now=now)
    material = haoke_client._normalize_task({"taskId": 2, "taskName": "课件", "taskType": 20, "finishStatus": 0}, "C", now=now)
    hw = haoke_client._normalize_task({"taskId": 3, "taskName": "作业", "taskType": 30, "endTime": "2026-12-20 23:59:00", "submitStatus": 0}, "C", now=now)
    quiz = haoke_client._normalize_task({"taskId": 4, "taskName": "测验", "taskType": 40, "endTime": "2026-12-30 23:59:00", "submitStatus": 1}, "C", now=now)
    exam = haoke_client._normalize_task({"taskId": 5, "taskName": "期末考", "taskType": 60, "endTime": "2027-01-05 09:00:00"}, "C", now=now)
    notice = haoke_client._normalize_task({"taskId": 6, "taskName": "通知", "taskType": 70}, "C", now=now)
    discuss = haoke_client._normalize_task({"taskId": 7, "taskName": "讨论", "taskType": 50}, "C", now=now)
    too_old = haoke_client._normalize_task({"taskId": 8, "taskName": "太久", "taskType": 30, "endTime": "2026-10-01 00:00:00"}, "C", now=now)

    assert checkin["item_type"] == "checkin" and checkin["remote_status"] == "submitted"
    assert material["item_type"] == "material" and material["remote_status"] == "pending"
    assert hw["item_type"] == "assignment" and hw["remote_status"] == "pending"  # 6 days ago -> retained!
    assert quiz["item_type"] == "quiz" and quiz["remote_status"] == "submitted"
    assert exam["item_type"] == "exam" and exam["remote_status"] == "unknown"
    assert notice["item_type"] == "notice"
    assert discuss["item_type"] == "other"
    assert too_old is None  # > 30 days ago -> dropped
    assert not hasattr(haoke_client, "_refreshing_users")


def test_haoke_merge_retained_items_keeps_unfinished_within_30_days():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=haoke_client.CST)
    old_items = [
        {"id": 1, "title": "Recent unfinished", "due_ts": "2026-12-10T23:59:00+08:00", "remote_status": "pending"},
        {"id": 2, "title": "Recent submitted", "due_ts": "2026-12-10T23:59:00+08:00", "remote_status": "submitted"},
        {"id": 3, "title": "Expired >30d", "due_ts": "2026-11-01T23:59:00+08:00", "remote_status": "pending"},
    ]
    merged = haoke_client._merge_retained_items([], old_items, now=now)
    assert [i["id"] for i in merged] == [1]


# =====================================================================
# 2. Ketangpai: keep completed, remember_password auto-reauth, partial course resilience
# =====================================================================


def test_ketangpai_keeps_completed_items_and_removes_platform_http_filter(tmp_path, monkeypatch):
    ud = _user_dir(tmp_path)
    monkeypatch.setattr(ketangpai_client, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ketangpai_client, "KEY_FILE", tmp_path / ".encryption_key")
    monkeypatch.setattr(ketangpai_client, "user_dir", ud)
    monkeypatch.setattr(platform_http, "user_dir", ud)

    assert not hasattr(ketangpai_client, "_token_cache")

    hw_done = ketangpai_client._parse_assignment({"id": "h1", "title": "HW1", "mstatus": 1, "endtime": "2026-12-30 23:59:00"}, "c1", "Math")
    hw_pending = ketangpai_client._parse_assignment({"id": "h2", "title": "HW2", "mstatus": 3, "endtime": "2026-12-30 23:59:00"}, "c1", "Math")
    test_done = ketangpai_client._parse_test({"id": "t1", "title": "Quiz1", "submit_state": 1, "over": 1}, "c1", "Math")
    test_pending = ketangpai_client._parse_test({"id": "t2", "title": "Quiz2", "submit_state": 0, "over": 0}, "c1", "Math")

    assert hw_done["remote_status"] == "submitted" and hw_done["item_type"] == "assignment"
    assert hw_pending["remote_status"] == "pending" and hw_pending["item_type"] == "assignment"
    assert test_done["remote_status"] == "submitted" and test_done["item_type"] == "quiz"
    assert test_pending["remote_status"] == "pending" and test_pending["item_type"] == "quiz"

    ketangpai_client._save_token("alice", "tok")
    write_json_file(ud("alice") / "ketangpai_cache.json", {"_ts": 9999999999, "items": [hw_done, hw_pending, test_done], "sync_complete": True})
    proj = platform_http.cached_assignments("alice", "ketangpai")
    assert [i["id"] for i in proj["items"]] == ["ktp_hw_h1", "ktp_hw_h2", "ktp_test_t1"]


def test_ketangpai_remember_password_auto_reauth_and_needs_reauth(tmp_path, monkeypatch):
    ud = _user_dir(tmp_path)
    monkeypatch.setattr(ketangpai_client, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ketangpai_client, "KEY_FILE", tmp_path / ".encryption_key")
    monkeypatch.setattr(ketangpai_client, "user_dir", ud)

    # 1. Login with remember_password=True
    def login_post(url, **kw):
        resp = MagicMock(status_code=200)
        if "/UserApi/login" in url:
            resp.json.return_value = {"status": 1, "data": {"token": "tok_renewed"}}
            return resp
        if "/courseApi/simpleLists" in url:
            tok = kw.get("headers", {}).get("token")
            if tok == "tok_old":
                resp.json.return_value = {"status": 0, "code": 401, "message": "token已过期"}
            else:
                resp.json.return_value = {"status": 1, "data": {"toplists": [], "lists": []}}
            return resp
        resp.json.return_value = {"status": 1, "data": {"lists": [], "pageTotal": 1}}
        return resp

    monkeypatch.setattr(ketangpai_client.requests, "post", login_post)
    assert ketangpai_client.password_login("alice", "u@test.com", "secret", remember_password=True)["ok"] is True
    # Simulate old expired token
    ketangpai_client._save_token("alice", "tok_old")

    res = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res["ok"] is True
    assert ketangpai_client._load_token("alice") == "tok_renewed"

    # 2. Without saved password -> needs_reauth (preserves fallback cache if present)
    ketangpai_client._clear_saved_credentials("alice")
    ketangpai_client._save_token("alice", "tok_old")
    res2 = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res2["cached"] is True
    assert res2["code"] == "needs_reauth"
    assert res2["needs_reauth"] is True

    # 3. Without cache and without saved password -> ok=False + needs_reauth
    (ud("alice") / "ketangpai_cache.json").unlink()
    res3 = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res3["ok"] is False
    assert res3["code"] == "needs_reauth"
    assert res3["needs_reauth"] is True


def test_ketangpai_single_course_failure_preserves_batch(tmp_path, monkeypatch):
    ud = _user_dir(tmp_path)
    monkeypatch.setattr(ketangpai_client, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ketangpai_client, "KEY_FILE", tmp_path / ".encryption_key")
    monkeypatch.setattr(ketangpai_client, "user_dir", ud)

    ketangpai_client._save_token("alice", "tok_ok")
    write_json_file(
        ud("alice") / "ketangpai_cache.json",
        {
            "_ts": 1,
            "items": [
                {"id": "ktp_hw_old_c2", "title": "Old C2", "due_ts": None, "url": "https://www.ketangpai.com/#/courseHome?courseId=c2&tabActive=4"}
            ],
        },
    )

    def fake_post(url, **kw):
        resp = MagicMock(status_code=200)
        if "/courseApi/simpleLists" in url:
            resp.json.return_value = {
                "status": 1,
                "data": {
                    "toplists": [],
                    "lists": [
                        {"id": "c1", "coursename": "Course 1", "fixTerm": "202620271", "classending": "0"},
                        {"id": "c2", "coursename": "Course 2", "fixTerm": "202620271", "classending": "0"},
                    ],
                },
            }
            return resp
        payload = kw.get("json", {})
        if payload.get("courseid") == "c1":
            resp.json.return_value = {
                "status": 1,
                "data": {"pageTotal": 1, "lists": [{"id": "new1", "title": "New C1", "mstatus": 0}] if payload.get("contenttype") == 4 else []},
            }
            return resp
        # c2 fails with transient non-auth error
        resp.json.return_value = {"status": 0, "message": "temporary upstream error"}
        return resp

    monkeypatch.setattr(ketangpai_client.requests, "post", fake_post)
    res = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res["ok"] is True
    assert res["partial"] is True
    assert res["sync_complete"] is False
    ids = {i["id"] for i in res["items"]}
    assert ids == {"ktp_hw_new1", "ktp_hw_old_c2"}


# =====================================================================
# 3. Zhixuemeng: active semester filter, 30d retention, remember_password auto-reauth
# =====================================================================


def test_zhixuemeng_active_semester_selection_and_fallback():
    assert not hasattr(zhixuemeng_client, "_token_cache")

    records_with_sem = [
        {"courseCode": "OLD1", "semester_dictText": "2025-2026学年第一学期"},
        {"courseCode": "NEW1", "semester_dictText": "2025-2026学年第二学期"},
        {"courseCode": "NEW2", "semester_dictText": "2025-2026学年第二学期"},
    ]
    assert zhixuemeng_client._select_active_course_codes(records_with_sem) == ["NEW1", "NEW2"]

    records_no_sem = [{"courseCode": "A1"}, {"courseCode": "B2"}]
    assert zhixuemeng_client._select_active_course_codes(records_no_sem) == ["A1", "B2"]


def test_zhixuemeng_parse_assignment_retains_recent_overdue_and_maps_fields():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=zhixuemeng_client.CST)
    recent_overdue = zhixuemeng_client._parse_assignment(
        {"id": "1", "title": "Overdue 5d", "endTime": "2026-12-21 23:59:59", "workCls": "10", "workCls_dictText": "作业", "submitStatus": 0},
        "C1",
        now=now,
    )
    submitted_quiz = zhixuemeng_client._parse_assignment(
        {"id": "2", "title": "Quiz", "endTime": "2026-12-28 18:00:00", "workCls": "20", "workCls_dictText": "测验", "submitStatus": 1},
        "C1",
        now=now,
    )
    too_old = zhixuemeng_client._parse_assignment(
        {"id": "3", "title": "Old", "endTime": "2026-10-01 00:00:00"},
        "C1",
        now=now,
    )

    assert recent_overdue is not None
    assert recent_overdue["item_type"] == "assignment"
    assert recent_overdue["remote_status"] == "pending"
    assert recent_overdue["due_str"] == "12-21 23:59"
    assert submitted_quiz["item_type"] == "quiz"
    assert submitted_quiz["remote_status"] == "submitted"
    assert too_old is None


def test_zhixuemeng_remember_password_auto_reauth_and_needs_reauth(tmp_path, monkeypatch):
    ud = _user_dir(tmp_path)
    monkeypatch.setattr(zhixuemeng_client, "DATA_DIR", tmp_path)
    monkeypatch.setattr(zhixuemeng_client, "KEY_FILE", tmp_path / ".encryption_key")
    monkeypatch.setattr(zhixuemeng_client, "user_dir", ud)

    old_tok = _fake_jwt("zxm_u1")
    new_tok = _fake_jwt("zxm_u1") + "_new"

    def fake_post(url, **kw):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"success": True, "result": {"token": new_tok}}
        return resp

    def fake_get(url, **kw):
        tok = kw.get("headers", {}).get("X-Access-Token")
        resp = MagicMock(status_code=401 if tok == old_tok else 200)
        if tok == old_tok:
            resp.json.return_value = {"success": False, "code": 401, "message": "Token失效，请重新登录"}
        elif "/edu/eduCourseUser/list" in url:
            resp.json.return_value = {"success": True, "result": {"records": []}}
        else:
            resp.json.return_value = {"success": True, "result": {"records": []}}
        return resp

    monkeypatch.setattr(zhixuemeng_client.requests, "post", fake_post)
    monkeypatch.setattr(zhixuemeng_client.requests, "get", fake_get)

    assert zhixuemeng_client.password_login("alice", "zxm_u1", "pwd", remember_password=True)["ok"] is True
    zhixuemeng_client._save_token("alice", old_tok)
    res = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res["ok"] is True
    assert zhixuemeng_client._load_token("alice") == new_tok

    # Without saved password -> needs_reauth (preserves fallback cache if present)
    zhixuemeng_client._clear_saved_credentials("alice")
    zhixuemeng_client._save_token("alice", old_tok)
    res2 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res2["cached"] is True
    assert res2["code"] == "needs_reauth"
    assert res2["needs_reauth"] is True

    # Without cache and without saved password -> ok=False + needs_reauth
    (ud("alice") / "zhixuemeng_cache.json").unlink()
    res3 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res3["ok"] is False
    assert res3["code"] == "needs_reauth"
    assert res3["needs_reauth"] is True


# =====================================================================
# 4. Zhihuishu: completed tab kept, Fast Path API + fallback, single goto
# =====================================================================


def test_zhihuishu_task_type_and_api_fast_path_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)

    # Verify all taskType -> item_type mappings
    assert zhihuishu_browser.normalize_assignment({"id": 1, "taskType": 0})["item_type"] == "material"
    assert zhihuishu_browser.normalize_assignment({"id": 2, "taskType": 1})["item_type"] == "assignment"
    assert zhihuishu_browser.normalize_assignment({"id": 3, "taskType": 2})["item_type"] == "exam"
    assert zhihuishu_browser.normalize_assignment({"id": 4, "taskType": 3})["item_type"] == "other"
    assert zhihuishu_browser.normalize_assignment({"id": 5, "taskType": 4})["item_type"] == "quiz"
    assert zhihuishu_browser.normalize_assignment({"id": 6, "taskType": 5})["item_type"] == "checkin"
    assert zhihuishu_browser.normalize_assignment({"id": 7, "taskType": 7})["item_type"] == "notice"

    # Fast Path API success (returns both pending & submitted)
    class FakeApiSession:
        def __init__(self, fail_auth=False):
            self.headers = {}
            self.cookies = MagicMock()
            self.fail_auth = fail_auth

        def get(self, url, params=None, timeout=15):
            resp = MagicMock()
            if self.fail_auth:
                resp.status_code = 403
                resp.json.return_value = {"code": 403, "message": "风控拦截"}
                return resp
            resp.status_code = 200
            if params.get("status") == 0:
                resp.json.return_value = {"code": 200, "data": [{"id": 10, "taskName": "未交作业", "taskType": 1}]}
            else:
                resp.json.return_value = {"code": 200, "data": [{"id": 11, "taskName": "已交测验", "taskType": 4}]}
            return resp

        def close(self):
            pass

    meta = [{"course": "普通化学", "recruitAndCourseId": "123", "classId": "456", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/123/456"}]
    res = zhihuishu_browser.fetch_assignments_via_api([{"name": "CASLOGC", "value": "abc"}], meta, session=FakeApiSession())
    assert res is not None and res.ok is True
    by_id = {i["id"]: i for i in res.items}
    assert by_id["zhs_10"]["remote_status"] == "pending" and by_id["zhs_10"]["item_type"] == "assignment"
    assert by_id["zhs_11"]["remote_status"] == "submitted" and by_id["zhs_11"]["item_type"] == "quiz"

    # Auth / risk-control failure -> returns None to trigger headless fallback
    assert zhihuishu_browser.fetch_assignments_via_api([{"name": "CASLOGC", "value": "abc"}], meta, session=FakeApiSession(fail_auth=True)) is None
    assert zhihuishu_browser.fetch_assignments_via_api([], meta) is None
    assert zhihuishu_browser.fetch_assignments_via_api([{"name": "c", "value": "v"}], []) is None


def test_zhihuishu_run_user_cycle_navigates_onlinestuh5_once(monkeypatch):
    gotos = []

    class FakePage:
        def __init__(self):
            self.url = zhihuishu_browser.KEEPALIVE_URL
            self.context = FakeContext(self)

        def goto(self, url, **kw):
            gotos.append(url)
            self.url = url

        def wait_for_load_state(self, *a, **kw):
            pass

        def locator(self, sel):
            loc = MagicMock()
            loc.inner_text.return_value = "我的课程"
            return loc

        def evaluate(self, *a, **kw):
            return []

    class FakeContext:
        def __init__(self, page=None):
            self.pages = [page] if page else [FakePage()]

        def cookies(self):
            return [{"name": "CASLOGC", "value": "ok"}]

        def close(self):
            pass

    class FakePW:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    ctx = FakeContext()
    monkeypatch.setattr(zhihuishu_browser, "_playwright", lambda: FakePW())
    monkeypatch.setattr(zhihuishu_browser, "_new_context", lambda p, u: ctx)
    monkeypatch.setattr(zhihuishu_browser.time, "sleep", lambda *_: None)

    result = zhihuishu_browser.run_user_cycle("alice", should_fetch=True)
    assert result["session_ok"] is True
    # Only ONE goto to onlinestuh5 (not 3x!)
    assert gotos == [zhihuishu_browser.KEEPALIVE_URL]


def test_zhihuishu_worker_uses_fast_path_api_and_falls_back_on_none(tmp_path, monkeypatch):
    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 0})

    browser_called = []

    class FastPathBrowser:
        @staticmethod
        def load_api_session_meta(username):
            return [{"name": "CASLOGC", "value": "ok"}], [{"course": "Math"}]

        @staticmethod
        def fetch_assignments_via_api(cookies, course_meta):
            return zhihuishu_browser.AssignmentFetchResult(
                [{"id": "zhs_fast", "title": "Fast API item", "remote_status": "pending", "item_type": "assignment"}],
                ok=True,
            )

        @staticmethod
        def run_user_cycle(*a, **kw):
            browser_called.append(True)
            return {"session_ok": True, "fetch_result": []}

    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", FastPathBrowser, raising=False)
    ok = zhihuishu_worker._run_scheduled_cycle("alice", now=10_000.0, force_fetch=True)
    assert ok is True
    assert browser_called == []
    assert zhihuishu_store.load_cache("alice")["items"][0]["id"] == "zhs_fast"

    # Now API returns None (risk control) -> must fall back to browser
    class FallbackBrowser(FastPathBrowser):
        @staticmethod
        def fetch_assignments_via_api(cookies, course_meta):
            return None

        @staticmethod
        def run_user_cycle(*a, **kw):
            browser_called.append("fallback")
            return {
                "session_ok": True,
                "fetch_result": zhihuishu_browser.AssignmentFetchResult(
                    [{"id": "zhs_browser", "title": "Browser fallback"}], ok=True
                ),
            }

    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", FallbackBrowser, raising=False)
    ok2 = zhihuishu_worker._run_scheduled_cycle("alice", now=20_000.0, force_fetch=True)
    assert ok2 is True
    assert browser_called == ["fallback"]
    assert zhihuishu_store.load_cache("alice")["items"][0]["id"] == "zhs_browser"


# =====================================================================
# 5. Tongji OJ: retain Closed within 30 days, preserve metadata & canonical fields
# =====================================================================


def test_tongji_oj_retains_closed_within_30_days_and_preserves_metadata():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=tongji_oj_client.CST)
    assignments = [
        {
            "assignment_id": "10",
            "course_id": "45",
            "course": "数据结构",
            "title": "Open HW",
            "problem_count": 4,
            "coefficient": "100%",
            "start_time": "2026-12-01 00:00:00",
            "finish_time": "2026-12-30 23:59:59",
            "status": "Open",
        },
        {
            "assignment_id": "11",
            "course_id": "45",
            "course": "数据结构",
            "title": "Recently Closed HW",
            "problem_count": 3,
            "coefficient": "80%",
            "start_time": "2026-11-20 00:00:00",
            "finish_time": "2026-12-10 23:59:59",
            "status": "Closed",
        },
        {
            "assignment_id": "12",
            "course_id": "45",
            "course": "数据结构",
            "title": "Ancient Closed HW",
            "problem_count": 2,
            "coefficient": "0%",
            "start_time": "2026-09-01 00:00:00",
            "finish_time": "2026-10-01 23:59:59",
            "status": "Closed",
        },
    ]

    todos = tongji_oj_client.build_assignment_todos(assignments, now=now)
    assert [t["id"] for t in todos] == ["tjoj_11", "tjoj_10"]
    closed_item = todos[0]
    assert closed_item["start_time"] == "2026-11-20 00:00:00"
    assert closed_item["coefficient"] == "80%"
    assert closed_item["problem_count"] == 3
    assert closed_item["item_type"] == "assignment"
    assert closed_item["remote_status"] == "unknown"


# =====================================================================
# 6. platform_http: unified needs_reauth recording into platform_sync
# =====================================================================


@pytest.mark.parametrize("platform_name", ["ketangpai", "zhixuemeng"])
def test_platform_http_records_needs_reauth_state(tmp_path, monkeypatch, platform_name):
    ud = _user_dir(tmp_path)
    monkeypatch.setattr(platform_http, "user_dir", ud)
    monkeypatch.setattr(platform_sync, "user_dir", ud)
    import http_sync

    client = ketangpai_client if platform_name == "ketangpai" else zhixuemeng_client
    monkeypatch.setattr(client, "has_token", lambda u: True)
    monkeypatch.setattr(
        client,
        "fetch_assignments",
        lambda u, force_fetch=True: {
            "ok": False,
            "items": [],
            "code": "needs_reauth",
            "needs_reauth": True,
            "error": "登录态已失效，请重新登录",
        },
    )
    monkeypatch.setattr(http_sync, "submit_http_sync", lambda u, p, fn, **kw: (fn(), True)[1])

    assert platform_http.start_refresh("alice", platform_name) is True
    st = platform_sync.get("alice", platform_name)
    assert st["connection_state"] == "needs_reauth"
    assert st["error_code"] == "needs_reauth"
