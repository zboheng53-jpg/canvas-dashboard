"""Stage R3 Step 2B: 3-platform x 10-fault sync credibility matrix (Zhixuemeng, Ketangpai, Zhihuishu).

Covers all 30 fault-matrix cells plus platform_http cache/refresh integration:
  1. HTTP 200 login HTML -> schema_anomaly, cache strictly protected
  2. Empty list trustworthiness (complete_empty with has_cache=True vs directory failure directory_confirmed=False)
  3. Single course failure -> partial_success, confirmed updated (even with 0 items!), failed retained without
     advancing missing_streak or last_complete_sync_at, 1st failure immediately unconfirmed
  4. Mid-pagination failure & pagination cap overflow -> unconfirmed & cache protected
  5. Renamed fields -> schema_anomaly, 0 silent wipe / "zxm_" / "ktp_hw_" / "zhs_None"
  6. Password reauth failure (5xx transient vs wrong creds auth_expired vs HTML schema_anomaly, cache retained;
     Zhihuishu explicit N/A for password auto-reauth + browser session expiry -> auth_expired)
  7. Disconnect mid-sync -> connection_revision / write_check aborts writeback
  8. Out-of-order concurrent sync completions -> attempt_seq rejects stale earlier sync
  9. Upstream submitted + local reopened -> stays pending & retained even if upstream drops it
 10. Temporary upstream drop -> 30-day retention, missing_streak increment, item_counts, >30d pruning
"""
from __future__ import annotations

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

import auth
import http_sync
import ketangpai_client
import login_capacity
import platform_http
import platform_sync
import sync_credibility
import user_paths
import zhihuishu_browser
import zhihuishu_store
import zhihuishu_worker
import zhixuemeng_client
from credential_vault import SchemaAnomalyError
from platform_state import project_platform_items
from storage import read_json_file, write_json_file
from time_semantics import SHANGHAI_TZ


LOGIN_HTML = (
    "<!DOCTYPE html><html><head><title>统一身份认证登录</title></head>"
    "<body><form action='/sso/login'><input type='password' name='pwd'></form></body></html>"
)

FIXED_NOW = datetime(2026, 7, 9, 12, 0, tzinfo=SHANGHAI_TZ)


def _fake_jwt(username: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"username": username}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeResp:
    """Minimal requests.Response stand-in carrying real status_code, text, headers, and json()."""

    def __init__(self, *, status_code: int = 200, json_data=None, text: str | None = None, content_type: str = "application/json"):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = {"Content-Type": content_type}
        if text is not None:
            self.text = text
        elif json_data is not None:
            self.text = json.dumps(json_data, ensure_ascii=False)
        else:
            self.text = ""

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


def _register_alice(isolated_data):
    auth.register("alice", "password123")
    return user_paths.user_dir("alice")


# =====================================================================
# ZHIXUEMENG (10-FAULT MATRIX)
# =====================================================================


def test_zxm_fault1_http_200_login_html_protects_cache_and_marks_schema_anomaly(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    tok = _fake_jwt("zxm_alice")
    zhixuemeng_client._save_token("alice", tok)
    platform_sync.mark_connected("alice", "zhixuemeng")

    cache_file = u_dir / "zhixuemeng_cache.json"
    trusted = {
        "_ts": 1000.0,
        "_user": "zxm_alice",
        "sync_complete": True,
        "items": [{"id": "zxm_1", "course_id": "C1", "title": "原有作业", "due_ts": "2026-07-15T23:59:00+08:00"}],
    }
    write_json_file(cache_file, trusted)
    before_bytes = cache_file.read_bytes()

    # 1a. Course list endpoint returns HTTP 200 login HTML
    monkeypatch.setattr(
        zhixuemeng_client,
        "_http_get",
        lambda *a, **kw: FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html; charset=utf-8"),
    )
    res = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_state"] == "schema_anomaly"
    assert res["anomaly_code"] == "http_200_html_login"
    assert res["directory_confirmed"] is False
    assert res["expected_scope_count"] is None
    assert cache_file.read_bytes() == before_bytes

    st = platform_sync.get("alice", "zhixuemeng")
    assert st["sync_state"] == "schema_anomaly"
    assert st["anomaly_code"] == "http_200_html_login"
    assert st["directory_confirmed"] is False
    assert st["expected_scope_count"] is None
    assert st["last_complete_sync_at"] is None

    # 1b. Work list endpoint returns HTTP 200 login HTML
    def html_on_work(session, url, **kw):
        if "/eduCourseUser/list" in url:
            return FakeResp(json_data={"success": True, "result": {"records": [{"courseCode": "C1", "courseName": "高数"}]}})
        return FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html")

    monkeypatch.setattr(zhixuemeng_client, "_http_get", html_on_work)
    res2 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res2["sync_state"] == "schema_anomaly"
    assert res2["anomaly_code"] == "http_200_html_login"
    assert cache_file.read_bytes() == before_bytes

    # 1c. password_login returns HTTP 200 login HTML
    monkeypatch.setattr(
        zhixuemeng_client.requests,
        "post",
        lambda *a, **kw: FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html"),
    )
    login_res = zhixuemeng_client.password_login("alice", "u", "p")
    assert login_res["ok"] is False
    assert login_res["schema_anomaly"] is True
    assert login_res["code"] == "http_200_html_login"


def test_zxm_fault2_empty_list_trustworthiness_vs_directory_failure(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    tok = _fake_jwt("zxm_alice")
    zhixuemeng_client._save_token("alice", tok)
    platform_sync.mark_connected("alice", "zhixuemeng")
    cache_file = u_dir / "zhixuemeng_cache.json"

    # 2a. Valid empty course directory -> complete_empty, directory_confirmed=True, expected=0
    monkeypatch.setattr(
        zhixuemeng_client,
        "_http_get",
        lambda *a, **kw: FakeResp(json_data={"success": True, "result": {"records": []}}),
    )
    res = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res["ok"] is True
    assert res["sync_state"] == "complete_empty"
    assert res["directory_confirmed"] is True
    assert res["expected_scope_count"] == 0
    assert cache_file.exists()

    st = platform_sync.get("alice", "zhixuemeng")
    assert st["sync_state"] == "complete_empty"
    assert st["directory_confirmed"] is True
    assert st["expected_scope_count"] == 0
    assert st["last_complete_sync_at"] is not None
    prior_complete = st["last_complete_sync_at"]

    # 2b. Directory failure (HTTP 503) -> transient_failure, directory_confirmed=False, expected=None (NEVER 0!)
    before_bytes = cache_file.read_bytes()
    monkeypatch.setattr(zhixuemeng_client, "_http_get", lambda *a, **kw: FakeResp(status_code=503, text="Service Unavailable"))
    res_fail = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res_fail["sync_state"] == "transient_failure"
    assert res_fail["directory_confirmed"] is False
    assert res_fail["expected_scope_count"] is None
    assert cache_file.read_bytes() == before_bytes

    st_after = platform_sync.get("alice", "zhixuemeng")
    assert st_after["sync_state"] == "transient_failure"
    assert st_after["directory_confirmed"] is False
    assert st_after["expected_scope_count"] is None
    assert st_after["last_complete_sync_at"] == prior_complete


def test_zxm_fault3_single_course_failure_updates_empty_confirmed_and_preserves_failed(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    tok = _fake_jwt("zxm_alice")
    zhixuemeng_client._save_token("alice", tok)
    platform_sync.mark_connected("alice", "zhixuemeng")
    platform_sync.record_sync_outcome(
        "alice",
        "zhixuemeng",
        sync_credibility.SyncOutcome(platform="zhixuemeng", sync_state="complete_success", has_cache=True),
    )
    prior_complete = platform_sync.get("alice", "zhixuemeng")["last_complete_sync_at"]

    cache_file = u_dir / "zhixuemeng_cache.json"
    old_c1_done = {
        "id": "zxm_c1_done",
        "course_id": "C1",
        "course": "高等数学",
        "title": "旧已交作业",
        "remote_status": "submitted",
        "due_ts": "2026-07-15T23:59:00+08:00",
        "url": "https://h5.zhixuemeng.com/#/pages/class/banji_bjzy?courseCode=C1",
    }
    old_c2 = {
        "id": "zxm_c2_keep",
        "course_id": "C2",
        "course": "大学物理",
        "title": "物理实验",
        "remote_status": "pending",
        "missing_streak": 2,
        "last_seen_at": "2026-07-08T10:00:00+08:00",
        "due_ts": "2026-07-15T23:59:00+08:00",
        "url": "https://h5.zhixuemeng.com/#/pages/class/banji_bjzy?courseCode=C2",
    }
    write_json_file(cache_file, {"_ts": 1000.0, "_user": "zxm_alice", "sync_complete": True, "items": [old_c1_done, old_c2]})

    # C1 confirmed with 0 items (exercises fix of `if failed_courses and not items:` -> `not verified_courses`), C2 fails 503
    def fake_get(session, url, params=None, **kw):
        if "/eduCourseUser/list" in url:
            return FakeResp(json_data={
                "success": True,
                "result": {
                    "records": [
                        {"courseCode": "C1", "courseName": "高等数学"},
                        {"courseCode": "C2", "courseName": "大学物理"},
                    ]
                },
            })
        if params.get("courseCode") == "C1":
            return FakeResp(json_data={"success": True, "result": {"records": []}})
        return FakeResp(status_code=503, text="upstream timeout")

    monkeypatch.setattr(zhixuemeng_client, "_http_get", fake_get)
    res = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res["ok"] is True
    assert res["partial"] is True
    assert res["sync_complete"] is False
    assert res["sync_state"] == "partial_success"
    assert res["confirmed_scopes"] == [{"id": "C1", "name": "高等数学"}]
    assert len(res["unconfirmed_scopes"]) == 1
    assert res["unconfirmed_scopes"][0]["id"] == "C2"
    assert res["unconfirmed_scopes"][0]["name"] == "大学物理"

    # C1's old submitted item was cleared (confirmed updated with 0 items!), C2's item preserved without advancing missing_streak!
    saved = read_json_file(cache_file, {})
    assert saved["sync_complete"] is False
    assert saved["_ts"] == 1000.0  # did NOT advance fresh _ts!
    assert [it["id"] for it in saved["items"]] == ["zxm_c2_keep"]
    assert saved["items"][0]["missing_streak"] == 2
    assert res["item_counts"]["preserved_unconfirmed"] == 1

    # platform_http.cached_assignments marks partial cache stale=True!
    proj = platform_http.cached_assignments("alice", "zhixuemeng")
    assert proj["stale"] is True
    assert proj["sync_complete"] is False

    # First partial failure IMMEDIATELY flags unconfirmed and preserves last_complete_sync_at
    st = platform_sync.get("alice", "zhixuemeng")
    assert st["sync_state"] == "partial_success"
    assert st["last_complete_sync_at"] == prior_complete
    assert st["consecutive_failures"] == 1
    ev = platform_sync.response_sync("alice", "zhixuemeng", has_cache=True)
    assert ev["is_confirmed"] is False
    assert ev["ui_summary"] == "智学盟有 1 门课程尚未确认"


def test_zxm_fault4_mid_pagination_failure_and_cap_overflow_mark_unconfirmed(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    tok = _fake_jwt("zxm_alice")
    zhixuemeng_client._save_token("alice", tok)
    platform_sync.mark_connected("alice", "zhixuemeng")

    cache_file = u_dir / "zhixuemeng_cache.json"
    old_c2 = {
        "id": "zxm_c2_old",
        "course_id": "C2",
        "title": "C2旧作业",
        "due_ts": "2026-07-20T23:59:00+08:00",
        "url": "https://h5.zhixuemeng.com/#/pages/class/banji_bjzy?courseCode=C2",
    }
    write_json_file(cache_file, {"_ts": 500.0, "_user": "zxm_alice", "sync_complete": True, "items": [old_c2]})

    # 4a. Work pagination: C1 succeeds (2 pages), C2 fails on page 2 -> partial_success, C2 old cache preserved
    def fake_get_mid_page(session, url, params=None, **kw):
        if "/eduCourseUser/list" in url:
            return FakeResp(json_data={
                "success": True,
                "result": {"records": [{"courseCode": "C1", "courseName": "高数"}, {"courseCode": "C2", "courseName": "线代"}]},
            })
        cc = params.get("courseCode")
        page = int(params.get("pageNo", 1))
        if cc == "C1":
            if page == 1:
                return FakeResp(json_data={
                    "success": True,
                    "result": {"pages": 2, "records": [{"id": "w1", "title": "高数1", "endTime": "2099-07-10 23:59:00"}]},
                })
            return FakeResp(json_data={
                "success": True,
                "result": {"pages": 2, "records": [{"id": "w2", "title": "高数2", "endTime": "2099-07-11 23:59:00"}]},
            })
        # C2 page 1 succeeds, page 2 fails 503
        if page == 1:
            return FakeResp(json_data={
                "success": True,
                "result": {"pages": 3, "records": [{"id": "w3", "title": "线代1", "endTime": "2099-07-12 23:59:00"}]},
            })
        return FakeResp(status_code=503, text="page 2 error")

    monkeypatch.setattr(zhixuemeng_client, "_http_get", fake_get_mid_page)
    res = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_state"] == "partial_success"
    ids = {it["id"] for it in read_json_file(cache_file, {})["items"]}
    assert ids == {"zxm_w1", "zxm_w2", "zxm_c2_old"}
    assert res["unconfirmed_scopes"][0]["error_code"] == "pagination_failed"

    # 4b. Course directory pagination overflow (> MAX_COURSE_PAGES) -> transient_failure, directory_confirmed=False
    before_bytes = cache_file.read_bytes()
    monkeypatch.setattr(
        zhixuemeng_client,
        "_http_get",
        lambda *a, **kw: FakeResp(json_data={"success": True, "result": {"pages": 99, "records": [{"courseCode": "C1"}]}}),
    )
    res_ov = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res_ov["sync_state"] == "transient_failure"
    assert res_ov["code"] == "pagination_overflow"
    assert res_ov["directory_confirmed"] is False
    assert cache_file.read_bytes() == before_bytes


def test_zxm_fault5_renamed_fields_trigger_schema_anomaly_without_silent_wipe(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    tok = _fake_jwt("zxm_alice")
    zhixuemeng_client._save_token("alice", tok)
    platform_sync.mark_connected("alice", "zhixuemeng")
    cache_file = u_dir / "zhixuemeng_cache.json"
    write_json_file(cache_file, {"_ts": 1000.0, "_user": "zxm_alice", "sync_complete": True, "items": [{"id": "zxm_safe"}]})
    before_bytes = cache_file.read_bytes()

    # 5a. Non-empty course list with renamed `courseCode` -> schema_anomaly (zero silent empty wipe!)
    monkeypatch.setattr(
        zhixuemeng_client,
        "_http_get",
        lambda *a, **kw: FakeResp(json_data={"success": True, "result": {"records": [{"newCodeField": "C1"}]}}),
    )
    res1 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res1["sync_state"] == "schema_anomaly"
    assert res1["directory_confirmed"] is False
    assert cache_file.read_bytes() == before_bytes

    # 5b. Non-empty work list with renamed `id`/`title` -> schema_anomaly (zero "zxm_" collision!)
    def renamed_work(session, url, **kw):
        if "/eduCourseUser/list" in url:
            return FakeResp(json_data={"success": True, "result": {"records": [{"courseCode": "C1", "courseName": "高数"}]}})
        return FakeResp(json_data={"success": True, "result": {"records": [{"taskUuid": "99", "taskTitle": "新字段"}]}})

    monkeypatch.setattr(zhixuemeng_client, "_http_get", renamed_work)
    res2 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res2["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == before_bytes


def test_zxm_fault6_password_reauth_separates_5xx_wrong_creds_and_html(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    old_tok = _fake_jwt("zxm_alice")
    new_tok = _fake_jwt("zxm_alice") + "_new"
    zhixuemeng_client._save_token("alice", old_tok)
    zhixuemeng_client._save_credentials("alice", "zxm_alice", "secret")
    platform_sync.mark_connected("alice", "zhixuemeng")

    cache_file = u_dir / "zhixuemeng_cache.json"
    write_json_file(cache_file, {"_ts": 1000.0, "_user": "zxm_alice", "sync_complete": True, "items": [{"id": "zxm_saved"}]})
    before_bytes = cache_file.read_bytes()

    monkeypatch.setattr(
        zhixuemeng_client,
        "_http_get",
        lambda session, url, headers=None, **kw: (
            FakeResp(status_code=401, json_data={"success": False, "code": 401, "message": "Token expired"})
            if (headers or {}).get("X-Access-Token") == old_tok
            else FakeResp(json_data={"success": True, "result": {"records": []}})
        ),
    )

    # 6a. Reauth HTTP 503 -> transient_failure (NOT auth_expired), cache retained
    monkeypatch.setattr(zhixuemeng_client.requests, "post", lambda *a, **kw: FakeResp(status_code=503, text="busy"))
    r_503 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert r_503["sync_state"] == "transient_failure"
    assert r_503["code"] == "upstream_unavailable"
    assert not r_503.get("needs_reauth")
    assert platform_sync.get("alice", "zhixuemeng")["sync_state"] == "transient_failure"
    assert cache_file.read_bytes() == before_bytes

    # 6b. Reauth wrong password -> auth_expired (needs_reauth=True), cache retained
    monkeypatch.setattr(
        zhixuemeng_client.requests,
        "post",
        lambda *a, **kw: FakeResp(status_code=200, json_data={"success": False, "message": "密码错误"}),
    )
    r_bad = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert r_bad["sync_state"] == "auth_expired"
    assert r_bad["needs_reauth"] is True
    assert platform_sync.get("alice", "zhixuemeng")["connection_state"] == "needs_reauth"
    assert cache_file.read_bytes() == before_bytes

    # 6c. Reauth HTTP 200 HTML -> schema_anomaly, cache retained
    monkeypatch.setattr(
        zhixuemeng_client.requests,
        "post",
        lambda *a, **kw: FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html"),
    )
    r_html = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert r_html["sync_state"] == "schema_anomaly"
    assert platform_sync.get("alice", "zhixuemeng")["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == before_bytes

    # 6d. Reauth succeeds with bump_revision=False
    rev_before = zhixuemeng_client._connection_revision("alice")
    monkeypatch.setattr(
        zhixuemeng_client.requests,
        "post",
        lambda *a, **kw: FakeResp(status_code=200, json_data={"success": True, "result": {"token": new_tok}}),
    )
    r_ok = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert r_ok["ok"] is True
    assert r_ok["sync_state"] == "complete_empty"
    assert zhixuemeng_client._connection_revision("alice") == rev_before


def test_zxm_fault7_and_fault8_disconnect_mid_sync_and_out_of_order_attempts(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    tok = _fake_jwt("zxm_alice")
    zhixuemeng_client._save_token("alice", tok)
    platform_sync.mark_connected("alice", "zhixuemeng")
    cache_file = u_dir / "zhixuemeng_cache.json"
    write_json_file(cache_file, {"_ts": 1000.0, "_user": "zxm_alice", "sync_complete": True, "items": [{"id": "zxm_init"}]})
    init_bytes = cache_file.read_bytes()

    # Fault #7: Logout mid-flight bumps connection revision -> commit rejected, cache untouched
    def logout_mid_fetch(session, url, **kw):
        zhixuemeng_client.logout("alice")
        return FakeResp(json_data={"success": True, "result": {"records": []}})

    monkeypatch.setattr(zhixuemeng_client, "_http_get", logout_mid_fetch)
    res_disc = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res_disc["committed"] is False
    assert res_disc["reason"] == "revision_changed"
    assert cache_file.read_bytes() == init_bytes

    # Fault #8: Out-of-order concurrent completions (seq1 < seq2; seq2 commits first -> seq1 rejected)
    zhixuemeng_client._save_token("alice", tok)
    seq1, started1 = platform_sync.begin_sync_attempt()
    seq2, started2 = platform_sync.begin_sync_attempt()
    assert seq2 > seq1

    def respond_with(item_id, title):
        def _get(session, url, **kw):
            if "/eduCourseUser/list" in url:
                return FakeResp(json_data={"success": True, "result": {"records": [{"courseCode": "C1", "courseName": "高数"}]}})
            return FakeResp(json_data={
                "success": True,
                "result": {"records": [{"id": item_id, "title": title, "endTime": "2099-07-15 23:59:00"}]},
            })
        return _get

    monkeypatch.setattr(zhixuemeng_client, "_http_get", respond_with("new2", "最新任务"))
    res2 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True, attempt_seq=seq2, attempt_started_at=started2)
    assert res2["committed"] is True
    assert [it["id"] for it in read_json_file(cache_file, {})["items"]] == ["zxm_new2"]

    monkeypatch.setattr(zhixuemeng_client, "_http_get", respond_with("old1", "过期旧任务"))
    res1 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True, attempt_seq=seq1, attempt_started_at=started1)
    assert res1["committed"] is False
    assert res1["reason"] == "stale_attempt"
    assert [it["id"] for it in read_json_file(cache_file, {})["items"]] == ["zxm_new2"]
    assert platform_sync.get("alice", "zhixuemeng")["last_attempt_seq"] == seq2


def test_zxm_fault9_and_fault10_reopened_submitted_and_30d_retention_drop(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    tok = _fake_jwt("zxm_alice")
    zhixuemeng_client._save_token("alice", tok)
    platform_sync.mark_connected("alice", "zhixuemeng")
    monkeypatch.setattr(zhixuemeng_client, "now_shanghai", lambda: FIXED_NOW)
    cache_file = u_dir / "zhixuemeng_cache.json"

    # Seed 3 items: (a) reopened submitted, (b) pending within 30d, (c) pending expired >30d
    write_json_file(cache_file, {
        "_ts": 1000.0,
        "_user": "zxm_alice",
        "sync_complete": True,
        "items": [
            {"id": "zxm_reopen", "course_id": "C1", "title": "重开作业", "remote_status": "submitted", "due_ts": "2026-07-12T23:59:00+08:00"},
            {"id": "zxm_drop_recent", "course_id": "C1", "title": "临时消失作业", "remote_status": "pending", "due_ts": "2026-07-01T23:59:00+08:00"},
            {"id": "zxm_drop_old", "course_id": "C1", "title": "超期30天作业", "remote_status": "pending", "due_ts": "2026-05-01T23:59:00+08:00"},
        ],
    })
    zhixuemeng_client.update_state("alice", "uncomplete", "zxm_reopen")
    assert "zxm_reopen" in zhixuemeng_client.load_state("alice").get("reopened", [])

    # Sync 1: C1 returns empty [] (upstream dropped all 3 items)
    def empty_c1(session, url, **kw):
        if "/eduCourseUser/list" in url:
            return FakeResp(json_data={"success": True, "result": {"records": [{"courseCode": "C1", "courseName": "高数"}]}})
        return FakeResp(json_data={"success": True, "result": {"records": []}})

    monkeypatch.setattr(zhixuemeng_client, "_http_get", empty_c1)
    res1 = zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    assert res1["sync_state"] == "complete_success"
    by_id = {it["id"]: it for it in read_json_file(cache_file, {})["items"]}
    # Fault #9: upstream submitted + local reopened stays retained AND projects as pending!
    assert "zxm_reopen" in by_id
    assert by_id["zxm_reopen"]["missing_streak"] == 1
    projected = project_platform_items(list(by_id.values()), zhixuemeng_client.load_state("alice"), today_iso="2026-07-09")
    reopen_task = next(t for t in projected if t.raw["id"] == "zxm_reopen")
    assert reopen_task.state.status == "pending"

    # Fault #10: recent drop retained with missing_streak=1, >30d item pruned, item_counts accurate
    assert "zxm_drop_recent" in by_id
    assert by_id["zxm_drop_recent"]["retained_after_upstream_drop"] is True
    assert by_id["zxm_drop_recent"]["missing_streak"] == 1
    assert "zxm_drop_old" not in by_id
    assert res1["item_counts"]["retained"] == 2

    # Second consecutive drop advances missing_streak to 2
    zhixuemeng_client.fetch_assignments("alice", force_fetch=True)
    by_id2 = {it["id"]: it for it in read_json_file(cache_file, {})["items"]}
    assert by_id2["zxm_drop_recent"]["missing_streak"] == 2


# =====================================================================
# KETANGPAI (10-FAULT MATRIX)
# =====================================================================


def test_ktp_fault1_http_200_login_html_protects_cache_and_marks_schema_anomaly(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_ktp")
    platform_sync.mark_connected("alice", "ketangpai")

    cache_file = u_dir / "ketangpai_cache.json"
    write_json_file(cache_file, {"_ts": 1000.0, "sync_complete": True, "items": [{"id": "ktp_hw_1", "course_id": "c1"}]})
    before_bytes = cache_file.read_bytes()

    # 1a. fetch_courses HTTP 200 login HTML
    monkeypatch.setattr(
        ketangpai_client,
        "_http_post",
        lambda *a, **kw: FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html"),
    )
    res = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_state"] == "schema_anomaly"
    assert res["anomaly_code"] == "http_200_html_login"
    assert res["directory_confirmed"] is False
    assert res["expected_scope_count"] is None
    assert cache_file.read_bytes() == before_bytes

    # 1b. getCourseContent HTTP 200 login HTML
    def html_on_content(session, url, **kw):
        if "/courseApi/simpleLists" in url:
            return FakeResp(json_data={
                "status": 1,
                "data": {"toplists": [], "lists": [{"id": "c1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"}]},
            })
        return FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html")

    monkeypatch.setattr(ketangpai_client, "_http_post", html_on_content)
    res2 = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res2["sync_state"] == "schema_anomaly"
    assert res2["anomaly_code"] == "http_200_html_login"
    assert cache_file.read_bytes() == before_bytes

    # 1c. password_login HTTP 200 login HTML
    monkeypatch.setattr(
        ketangpai_client.requests,
        "post",
        lambda *a, **kw: FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html"),
    )
    login_res = ketangpai_client.password_login("alice", "u@test.com", "pwd")
    assert login_res["ok"] is False
    assert login_res["schema_anomaly"] is True
    assert login_res["code"] == "http_200_html_login"


def test_ktp_fault2_empty_list_trustworthiness_and_falsy_list_key_fix(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_ktp")
    platform_sync.mark_connected("alice", "ketangpai")
    cache_file = u_dir / "ketangpai_cache.json"

    # 2a. Legitimate empty `list: []` key (fixes falsy `content.get("list") or ...` bug!) -> complete_empty
    def fake_post_empty_list_key(session, url, **kw):
        if "/courseApi/simpleLists" in url:
            return FakeResp(json_data={
                "status": 1,
                "data": {"toplists": [], "lists": [{"id": "c1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"}]},
            })
        return FakeResp(json_data={"status": 1, "data": {"list": [], "pageTotal": 0}})

    monkeypatch.setattr(ketangpai_client, "_http_post", fake_post_empty_list_key)
    res = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res["ok"] is True
    assert res["sync_state"] == "complete_empty"
    assert res["directory_confirmed"] is True
    assert res["expected_scope_count"] == 1
    prior_complete = platform_sync.get("alice", "ketangpai")["last_complete_sync_at"]
    assert prior_complete is not None

    # 2b. Directory failure -> transient_failure, directory_confirmed=False, expected_scope_count=None
    before_bytes = cache_file.read_bytes()
    monkeypatch.setattr(ketangpai_client, "_http_post", lambda *a, **kw: FakeResp(status_code=503, text="down"))
    res_fail = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res_fail["sync_state"] == "transient_failure"
    assert res_fail["directory_confirmed"] is False
    assert res_fail["expected_scope_count"] is None
    assert cache_file.read_bytes() == before_bytes
    assert platform_sync.get("alice", "ketangpai")["last_complete_sync_at"] == prior_complete


def test_ktp_fault3_single_course_failure_partial_success_and_stale_cache(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_ktp")
    platform_sync.mark_connected("alice", "ketangpai")
    platform_sync.record_sync_outcome(
        "alice",
        "ketangpai",
        sync_credibility.SyncOutcome(platform="ketangpai", sync_state="complete_success", has_cache=True),
    )
    prior_complete = platform_sync.get("alice", "ketangpai")["last_complete_sync_at"]

    cache_file = u_dir / "ketangpai_cache.json"
    write_json_file(cache_file, {
        "_ts": 1000.0,
        "sync_complete": True,
        "items": [
            {"id": "ktp_hw_c1_done", "course_id": "c1", "title": "旧已交", "remote_status": "submitted", "url": "https://ktp/courseHome?courseId=c1&tabActive=4"},
            {"id": "ktp_hw_c2_old", "course_id": "c2", "title": "未确认课作业", "remote_status": "pending", "missing_streak": 3, "due_ts": "2026-07-15T23:59:00+08:00", "url": "https://ktp/courseHome?courseId=c2&tabActive=4"},
        ],
    })

    # c1 confirmed with 0 items, c2 fails 503
    def fake_post(session, url, json=None, **kw):
        if "/courseApi/simpleLists" in url:
            return FakeResp(json_data={
                "status": 1,
                "data": {
                    "toplists": [],
                    "lists": [
                        {"id": "c1", "coursename": "软件工程", "fixTerm": "202620271", "classending": "0"},
                        {"id": "c2", "coursename": "操作系统", "fixTerm": "202620271", "classending": "0"},
                    ],
                },
            })
        if (json or {}).get("courseid") == "c1":
            return FakeResp(json_data={"status": 1, "data": {"lists": [], "pageTotal": 0}})
        return FakeResp(status_code=503, text="error")

    monkeypatch.setattr(ketangpai_client, "_http_post", fake_post)
    res = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_state"] == "partial_success"
    assert res["partial"] is True
    assert res["sync_complete"] is False
    assert res["confirmed_scopes"] == [{"id": "c1", "name": "软件工程"}]
    assert res["unconfirmed_scopes"][0]["id"] == "c2"
    assert res["unconfirmed_scopes"][0]["name"] == "操作系统"

    saved = read_json_file(cache_file, {})
    assert saved["sync_complete"] is False
    assert saved["_ts"] == 1000.0
    assert [it["id"] for it in saved["items"]] == ["ktp_hw_c2_old"]
    assert saved["items"][0]["missing_streak"] == 3  # unchanged!

    proj = platform_http.cached_assignments("alice", "ketangpai")
    assert proj["stale"] is True
    assert proj["sync_complete"] is False

    ev = platform_sync.response_sync("alice", "ketangpai", has_cache=True)
    assert ev["is_confirmed"] is False
    assert ev["last_complete_sync_at"] == prior_complete
    assert ev["ui_summary"] == "课堂派有 1 门课程尚未确认"


def test_ktp_fault4_mid_pagination_missing_page_total_and_overflow(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_ktp")
    platform_sync.mark_connected("alice", "ketangpai")
    cache_file = u_dir / "ketangpai_cache.json"
    write_json_file(cache_file, {
        "_ts": 500.0,
        "sync_complete": True,
        "items": [{"id": "ktp_hw_c2_keep", "course_id": "c2", "title": "保留作业", "due_ts": "2026-07-20T23:59:00+08:00"}],
    })

    # 4a. c1 OK, c2 fails on page 2 of 3 -> partial_success, c2 old cache retained
    def fake_post_page2_fail(session, url, json=None, **kw):
        if "/courseApi/simpleLists" in url:
            return FakeResp(json_data={
                "status": 1,
                "data": {
                    "toplists": [],
                    "lists": [
                        {"id": "c1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"},
                        {"id": "c2", "coursename": "OS", "fixTerm": "202620271", "classending": "0"},
                    ],
                },
            })
        p = json or {}
        if p.get("courseid") == "c1":
            return FakeResp(json_data={"status": 1, "data": {"lists": [{"id": "ok1", "title": "软工1"}] if p.get("contenttype") == 4 else [], "pageTotal": 1}})
        if p.get("page") == 1:
            return FakeResp(json_data={"status": 1, "data": {"lists": [{"id": "p1", "title": "OS1"}], "pageTotal": 3}})
        return FakeResp(status_code=503, text="page 2 fail")

    monkeypatch.setattr(ketangpai_client, "_http_post", fake_post_page2_fail)
    res = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_state"] == "partial_success"
    assert res["unconfirmed_scopes"][0]["error_code"] == "pagination_failed"
    assert "ktp_hw_c2_keep" in {it["id"] for it in read_json_file(cache_file, {})["items"]}

    # 4b. Full 50-item page missing `pageTotal` -> unconfirmed (`pagination_incomplete`)
    full_page = [{"id": f"i{k}", "title": f"作业{k}"} for k in range(50)]
    monkeypatch.setattr(
        ketangpai_client,
        "_http_post",
        lambda *a, **kw: FakeResp(json_data={"status": 1, "data": {"lists": full_page}}),
    )
    assert ketangpai_client._scan_course_content("tok", "c1", "软工", 4) is None

    # 4c. `pageTotal` exceeds MAX_COURSE_CONTENT_PAGES -> _IncompleteCoursePages
    monkeypatch.setattr(
        ketangpai_client,
        "_http_post",
        lambda *a, **kw: FakeResp(json_data={"status": 1, "data": {"lists": [{"id": "x1", "title": "X"}], "pageTotal": 99}}),
    )
    with pytest.raises(ketangpai_client._IncompleteCoursePages):
        ketangpai_client._scan_course_content("tok", "c1", "软工", 4, raise_on_error=True)


def test_ktp_fault5_renamed_fields_trigger_schema_anomaly_no_collision(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_ktp")
    platform_sync.mark_connected("alice", "ketangpai")
    cache_file = u_dir / "ketangpai_cache.json"
    write_json_file(cache_file, {"_ts": 1000.0, "sync_complete": True, "items": [{"id": "ktp_hw_safe"}]})
    before_bytes = cache_file.read_bytes()

    # 5a. Non-empty courses missing `id` -> schema_anomaly (zero fake complete_empty!)
    monkeypatch.setattr(
        ketangpai_client,
        "_http_post",
        lambda *a, **kw: FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": [{"courseUuid": "c1", "coursename": "软工"}]}}),
    )
    res1 = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res1["sync_state"] == "schema_anomaly"
    assert res1["directory_confirmed"] is False
    assert cache_file.read_bytes() == before_bytes

    # 5b. Non-empty items missing `id`/`title` -> schema_anomaly (zero "ktp_hw_" collision!)
    def renamed_items(session, url, **kw):
        if "/courseApi/simpleLists" in url:
            return FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": [{"id": "c1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"}]}})
        return FakeResp(json_data={"status": 1, "data": {"lists": [{"hwUuid": "9", "hwTitle": "改名"}], "pageTotal": 1}})

    monkeypatch.setattr(ketangpai_client, "_http_post", renamed_items)
    res2 = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res2["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == before_bytes


def test_ktp_fault6_password_reauth_separates_5xx_wrong_creds_and_html(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_expired")
    ketangpai_client._save_credentials("alice", "u@test.com", "secret")
    platform_sync.mark_connected("alice", "ketangpai")
    cache_file = u_dir / "ketangpai_cache.json"
    write_json_file(cache_file, {"_ts": 1000.0, "sync_complete": True, "items": [{"id": "ktp_hw_saved"}]})
    before_bytes = cache_file.read_bytes()

    monkeypatch.setattr(
        ketangpai_client,
        "_http_post",
        lambda session, url, headers=None, **kw: (
            FakeResp(status_code=401, json_data={"status": 0, "code": 401, "message": "token过期"})
            if (headers or {}).get("token") == "tok_expired"
            else FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": []}})
        ),
    )

    # 6a. 503 -> transient_failure, cache untouched
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda *a, **kw: FakeResp(status_code=503, text="busy"))
    r_503 = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert r_503["sync_state"] == "transient_failure"
    assert not r_503.get("needs_reauth")
    assert cache_file.read_bytes() == before_bytes

    # 6b. Wrong password -> auth_expired, cache untouched
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda *a, **kw: FakeResp(json_data={"status": 0, "message": "密码错误"}))
    r_bad = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert r_bad["sync_state"] == "auth_expired"
    assert r_bad["needs_reauth"] is True
    assert platform_sync.get("alice", "ketangpai")["connection_state"] == "needs_reauth"
    assert cache_file.read_bytes() == before_bytes

    # 6c. HTML 200 -> schema_anomaly, cache untouched
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda *a, **kw: FakeResp(text=LOGIN_HTML, content_type="text/html"))
    r_html = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert r_html["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == before_bytes

    # 6d. Valid reauth succeeds with bump_revision=False
    rev_before = ketangpai_client._connection_revision("alice")
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda *a, **kw: FakeResp(json_data={"status": 1, "data": {"token": "tok_new"}}))
    r_ok = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert r_ok["ok"] is True
    assert r_ok["sync_state"] == "complete_empty"
    assert ketangpai_client._connection_revision("alice") == rev_before


def test_ktp_fault7_and_fault8_disconnect_mid_sync_and_out_of_order_attempts(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_ktp")
    platform_sync.mark_connected("alice", "ketangpai")
    cache_file = u_dir / "ketangpai_cache.json"
    write_json_file(cache_file, {"_ts": 1000.0, "sync_complete": True, "items": [{"id": "ktp_hw_init"}]})
    init_bytes = cache_file.read_bytes()

    # Fault #7: Logout mid-sync -> rejected cleanly
    def logout_mid_fetch(session, url, **kw):
        ketangpai_client.logout("alice")
        return FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": []}})

    monkeypatch.setattr(ketangpai_client, "_http_post", logout_mid_fetch)
    res_disc = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res_disc["committed"] is False
    assert res_disc["reason"] == "revision_changed"
    assert cache_file.read_bytes() == init_bytes

    # Fault #8: Out-of-order concurrent completions (seq2 commits before seq1 -> seq1 rejected)
    ketangpai_client._save_token("alice", "tok_ktp")
    seq1, started1 = platform_sync.begin_sync_attempt()
    seq2, started2 = platform_sync.begin_sync_attempt()

    def respond_with(hw_id, title):
        def _post(session, url, json=None, **kw):
            if "/courseApi/simpleLists" in url:
                return FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": [{"id": "c1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"}]}})
            if (json or {}).get("contenttype") == 4:
                return FakeResp(json_data={"status": 1, "data": {"lists": [{"id": hw_id, "title": title, "mstatus": 0}], "pageTotal": 1}})
            return FakeResp(json_data={"status": 1, "data": {"lists": [], "pageTotal": 0}})
        return _post

    monkeypatch.setattr(ketangpai_client, "_http_post", respond_with("new2", "最新"))
    res2 = ketangpai_client.fetch_assignments("alice", force_fetch=True, attempt_seq=seq2, attempt_started_at=started2)
    assert res2["committed"] is True
    assert [it["id"] for it in read_json_file(cache_file, {})["items"]] == ["ktp_hw_new2"]

    monkeypatch.setattr(ketangpai_client, "_http_post", respond_with("old1", "过期"))
    res1 = ketangpai_client.fetch_assignments("alice", force_fetch=True, attempt_seq=seq1, attempt_started_at=started1)
    assert res1["committed"] is False
    assert res1["reason"] == "stale_attempt"
    assert [it["id"] for it in read_json_file(cache_file, {})["items"]] == ["ktp_hw_new2"]


def test_ktp_fault9_and_fault10_reopened_submitted_and_30d_retention_drop(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    ketangpai_client._save_token("alice", "tok_ktp")
    platform_sync.mark_connected("alice", "ketangpai")
    monkeypatch.setattr(ketangpai_client, "now_shanghai", lambda: FIXED_NOW)
    cache_file = u_dir / "ketangpai_cache.json"

    write_json_file(cache_file, {
        "_ts": 1000.0,
        "sync_complete": True,
        "items": [
            {"id": "ktp_hw_reopen", "course_id": "c1", "title": "重开作业", "remote_status": "submitted", "due_ts": "2026-07-12T23:59:00+08:00"},
            {"id": "ktp_hw_recent", "course_id": "c1", "title": "临时消失", "remote_status": "pending", "due_ts": "2026-07-02T23:59:00+08:00"},
            {"id": "ktp_hw_ancient", "course_id": "c1", "title": "超期消失", "remote_status": "pending", "due_ts": "2026-05-01T23:59:00+08:00"},
        ],
    })
    ketangpai_client.update_state("alice", "uncomplete", "ktp_hw_reopen")

    def empty_c1(session, url, **kw):
        if "/courseApi/simpleLists" in url:
            return FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": [{"id": "c1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"}]}})
        return FakeResp(json_data={"status": 1, "data": {"lists": [], "pageTotal": 0}})

    monkeypatch.setattr(ketangpai_client, "_http_post", empty_c1)
    res = ketangpai_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_state"] == "complete_success"
    by_id = {it["id"]: it for it in read_json_file(cache_file, {})["items"]}
    assert "ktp_hw_reopen" in by_id and by_id["ktp_hw_reopen"]["missing_streak"] == 1
    assert "ktp_hw_recent" in by_id and by_id["ktp_hw_recent"]["retained_after_upstream_drop"] is True
    assert "ktp_hw_ancient" not in by_id
    assert res["item_counts"]["retained"] == 2

    projected = project_platform_items(list(by_id.values()), ketangpai_client.load_state("alice"), today_iso="2026-07-09")
    assert next(t for t in projected if t.raw["id"] == "ktp_hw_reopen").state.status == "pending"


# =====================================================================
# ZHIHUISHU (10-FAULT MATRIX)
# =====================================================================


class _FakeApiSession:
    def __init__(self, handler):
        self.headers = {}
        self.cookies = MagicMock()
        self._handler = handler

    def get(self, url, params=None, timeout=15):
        return self._handler(url, params or {})

    def close(self):
        pass


def test_zhs_fault1_http_200_login_html_on_fast_path_protects_cache_without_browser(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    zhihuishu_store.save_cache("alice", [{"id": "zhs_safe", "title": "旧作业"}], fetched_at=1000.0)
    cache_file = u_dir / "zhihuishu_cache.json"
    before_bytes = cache_file.read_bytes()

    meta = [{"course": "普通化学", "recruitAndCourseId": "123", "classId": "456", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/123/456"}]
    api_res = zhihuishu_browser.fetch_assignments_via_api(
        [{"name": "CASLOGC", "value": "abc"}],
        meta,
        session=_FakeApiSession(lambda u, p: FakeResp(status_code=200, text=LOGIN_HTML, content_type="text/html")),
    )
    assert api_res is not None
    assert api_res.ok is False
    assert api_res.sync_state == "schema_anomaly"
    assert api_res.anomaly_code == "http_200_html_login"

    # Worker commits schema_anomaly directly without launching Playwright or touching cache!
    browser = MagicMock()
    browser.load_api_session_meta.return_value = ([{"name": "CASLOGC", "value": "abc"}], meta)
    browser.fetch_assignments_via_api.return_value = api_res
    browser.run_user_cycle.side_effect = AssertionError("must not fall back to browser on schema_anomaly")
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)

    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is False
    assert cache_file.read_bytes() == before_bytes
    st = platform_sync.get("alice", "zhihuishu")
    assert st["sync_state"] == "schema_anomaly"
    assert st["anomaly_code"] == "http_200_html_login"


def test_zhs_fault2_empty_list_trustworthiness_fixes_has_cache_and_fail_closed_browser(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 0})
    meta = [{"course": "普通化学", "recruitAndCourseId": "123", "classId": "456", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/123/456"}]

    # 2a. Confirmed empty fast-path -> complete_empty WITH has_cache=True (fixes bool(items_to_save) bug!)
    empty_api_res = zhihuishu_browser.fetch_assignments_via_api(
        [{"name": "CASLOGC", "value": "abc"}],
        meta,
        session=_FakeApiSession(lambda u, p: FakeResp(json_data={"code": 200, "data": []})),
    )
    assert empty_api_res is not None
    assert empty_api_res.sync_state == "complete_empty"

    browser = MagicMock()
    browser.load_api_session_meta.return_value = ([{"name": "CASLOGC", "value": "abc"}], meta)
    browser.fetch_assignments_via_api.return_value = empty_api_res
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)

    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is True
    assert zhihuishu_store.has_cache("alice") is True
    loaded_cache = zhihuishu_store.load_cache("alice")
    assert loaded_cache["items"] == []
    assert loaded_cache["sync_complete"] is True
    assert loaded_cache["has_cache"] is True

    st = platform_sync.get("alice", "zhihuishu")
    assert st["sync_state"] == "complete_empty"
    assert st["data_state"] == "fresh"
    assert st["directory_confirmed"] is True
    assert st["expected_scope_count"] == 1
    assert st["last_complete_sync_at"] is not None
    prior_complete = st["last_complete_sync_at"]

    # 2b. Browser zero course_links without explicit empty-enrollment marker -> fail-closed schema_anomaly
    class EmptyUnrecognizedPage:
        url = zhihuishu_browser.ASSIGNMENTS_URL

        def goto(self, *a, **kw):
            pass

        def evaluate(self, *a, **kw):
            return []

    monkeypatch.setattr(zhihuishu_browser.time, "sleep", lambda _: None)
    monkeypatch.setattr(zhihuishu_browser, "_wait_for_spa", lambda _: None)
    monkeypatch.setattr(zhihuishu_browser, "_collect_smart_course_links", lambda _: [])
    page_res = zhihuishu_browser._fetch_assignments_page(EmptyUnrecognizedPage(), "alice")
    assert page_res.ok is False
    assert page_res.sync_state == "schema_anomaly"
    assert page_res.directory_confirmed is False
    assert page_res.expected_scope_count is None

    # Worker preserves previous complete_sync timestamp & cache when browser reports schema_anomaly
    browser2 = MagicMock()
    browser2.load_api_session_meta.return_value = (None, [])
    browser2.run_user_cycle.return_value = {"session_ok": True, "fetch_result": page_res}
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser2, raising=False)
    monkeypatch.setattr(login_capacity, "worker_browser_slot", lambda *a, **kw: nullcontext())
    assert zhihuishu_worker.run_scheduled_cycle("alice", now=6000.0, force_fetch=True) is False

    st2 = platform_sync.get("alice", "zhihuishu")
    assert st2["sync_state"] == "schema_anomaly"
    assert st2["directory_confirmed"] is False
    assert st2["expected_scope_count"] is None
    assert st2["last_complete_sync_at"] == prior_complete


def test_zhs_worker_does_not_advance_success_for_inconsistent_scope_count(isolated_data, monkeypatch):
    _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    browser = MagicMock()
    browser.load_api_session_meta.return_value = ([{"name": "test"}], [{"course": "高数"}])
    browser.fetch_assignments_via_api.return_value = zhihuishu_browser.AssignmentFetchResult(
        [], expected_scope_count=2, directory_confirmed=True, succeeded_courses=["高数"],
    )
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)
    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is False
    status = zhihuishu_store.load_status("alice")
    assert not status["sync_complete"] and status["last_fetch_at"] == 1000.0
    assert platform_sync.get("alice", "zhihuishu")["sync_state"] == "schema_anomaly"
    assert not zhihuishu_store.has_cache("alice")


def test_zhs_fault3_single_course_failure_preserves_unconfirmed_and_marks_cache_stale(isolated_data, monkeypatch):
    _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    platform_sync.record_sync_outcome(
        "alice",
        "zhihuishu",
        sync_credibility.SyncOutcome(platform="zhihuishu", sync_state="complete_success", has_cache=True),
    )
    prior_complete = platform_sync.get("alice", "zhihuishu")["last_complete_sync_at"]

    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    zhihuishu_store.save_cache(
        "alice",
        [
            {"id": "zhs_c1_done", "course": "普通化学", "course_id": "100/1", "title": "旧已交", "remote_status": "submitted"},
            {"id": "zhs_c2_old", "course": "大学物理", "course_id": "200/2", "title": "未确认物理", "remote_status": "pending", "missing_streak": 4},
        ],
        fetched_at=1000.0,
    )

    meta = [
        {"course": "普通化学", "recruitAndCourseId": "100", "classId": "1", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/100/1"},
        {"course": "大学物理", "recruitAndCourseId": "200", "classId": "2", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/200/2"},
    ]

    # Course 100/1 confirmed with 0 items, Course 200/2 fails 503
    def handler(url, params):
        if params.get("recruitAndCourseId") == "100":
            return FakeResp(json_data={"code": 200, "data": []})
        return FakeResp(status_code=503, text="error")

    api_res = zhihuishu_browser.fetch_assignments_via_api([{"name": "CASLOGC", "value": "abc"}], meta, session=_FakeApiSession(handler))
    assert api_res.ok is True and api_res.partial is True and api_res.sync_state == "partial_success"
    assert api_res.confirmed_scopes == [{"id": "100/1", "name": "普通化学"}]
    assert api_res.unconfirmed_scopes[0]["id"] == "200/2"

    browser = MagicMock()
    browser.load_api_session_meta.return_value = ([{"name": "CASLOGC", "value": "abc"}], meta)
    browser.fetch_assignments_via_api.return_value = api_res
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)

    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is False
    cache = zhihuishu_store.load_cache("alice")
    assert cache["sync_complete"] is False
    assert cache["stale"] is True
    assert cache["fetched_at"] == 1000.0  # did NOT advance!
    assert [it["id"] for it in cache["items"]] == ["zhs_c2_old"]
    assert cache["items"][0]["missing_streak"] == 4  # did NOT advance!

    st = platform_sync.get("alice", "zhihuishu")
    assert st["sync_state"] == "partial_success"
    assert st["error_code"] == "partial_fetch"
    assert st["last_complete_sync_at"] == prior_complete
    ev = platform_sync.response_sync("alice", "zhihuishu", has_cache=True)
    assert ev["is_confirmed"] is False
    assert ev["ui_summary"] == "智慧树有 1 门课程尚未确认"


def test_zhs_fault4_mid_pagination_failure_and_overflow_in_fast_path(isolated_data):
    meta = [
        {"course": "普通化学", "recruitAndCourseId": "100", "classId": "1", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/100/1"},
        {"course": "大学物理", "recruitAndCourseId": "200", "classId": "2", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/200/2"},
    ]

    # 4a. Course 100/1 succeeds across 2 pages; Course 200/2 fails on page 2 of 3
    def handler(url, params):
        rcid = params.get("recruitAndCourseId")
        page = int(params.get("pageNo", 1))
        if rcid == "100":
            if params.get("status") == 0:
                if page == 1:
                    return FakeResp(json_data={"code": 200, "pages": 2, "data": [{"id": 1, "taskName": "化学1", "taskType": 1}]})
                return FakeResp(json_data={"code": 200, "pages": 2, "data": [{"id": 2, "taskName": "化学2", "taskType": 1}]})
            return FakeResp(json_data={"code": 200, "pages": 1, "data": []})
        if page == 1:
            return FakeResp(json_data={"code": 200, "pages": 3, "data": [{"id": 3, "taskName": "物理1", "taskType": 1}]})
        return FakeResp(status_code=503, text="page 2 fail")

    res = zhihuishu_browser.fetch_assignments_via_api([{"name": "CASLOGC", "value": "abc"}], meta, session=_FakeApiSession(handler))
    assert res is not None
    assert res.sync_state == "partial_success"
    assert {it["id"] for it in res.items} == {"zhs_1", "zhs_2"}
    assert all(it["course_id"] == "100/1" for it in res.items)
    assert res.unconfirmed_scopes[0]["id"] == "200/2"
    assert res.unconfirmed_scopes[0]["error_code"] == "pagination_failed"

    # 4b. Pagination overflow (> MAX_API_PAGES) marks course unconfirmed
    def overflow_handler(url, params):
        if params.get("recruitAndCourseId") == "100":
            return FakeResp(json_data={"code": 200, "data": []})
        return FakeResp(json_data={"code": 200, "pages": 99, "data": [{"id": 9, "taskName": "超页", "taskType": 1}]})

    res_ov = zhihuishu_browser.fetch_assignments_via_api([{"name": "CASLOGC", "value": "abc"}], meta, session=_FakeApiSession(overflow_handler))
    assert res_ov.sync_state == "partial_success"
    assert res_ov.unconfirmed_scopes[0]["error_code"] == "pagination_overflow"


def test_zhs_fault5_renamed_fields_eliminates_zhs_none_and_protects_cache(isolated_data):
    # Direct normalize_assignment rejects empty/renamed record -> SchemaAnomalyError (never "zhs_None"!)
    with pytest.raises(SchemaAnomalyError):
        zhihuishu_browser.normalize_assignment({"unknownField": "value"})

    meta = [{"course": "普通化学", "recruitAndCourseId": "100", "classId": "1", "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/100/1"}]
    # Fast-path returns non-empty list with renamed id/title keys -> schema_anomaly
    res = zhihuishu_browser.fetch_assignments_via_api(
        [{"name": "CASLOGC", "value": "abc"}],
        meta,
        session=_FakeApiSession(lambda u, p: FakeResp(json_data={"code": 200, "data": [{"newWorkUuid": 1, "newLabel": "改名"}]})),
    )
    assert res is not None
    assert res.ok is False
    assert res.sync_state == "schema_anomaly"
    assert res.items == []

    # Missing `data` key -> schema_anomaly
    res_missing = zhihuishu_browser.fetch_assignments_via_api(
        [{"name": "CASLOGC", "value": "abc"}],
        meta,
        session=_FakeApiSession(lambda u, p: FakeResp(json_data={"code": 200, "records": []})),
    )
    assert res_missing is not None
    assert res_missing.ok is False
    assert res_missing.sync_state == "schema_anomaly"


def test_zhs_fault6_session_expiry_marks_auth_expired_and_preserves_cache(isolated_data, monkeypatch):
    """Zhihuishu has no password auto-reauth (browser/cookie session only); expired session -> auth_expired."""
    u_dir = _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    zhihuishu_store.save_cache("alice", [{"id": "zhs_keep", "title": "旧缓存"}], fetched_at=1000.0)
    cache_file = u_dir / "zhihuishu_cache.json"
    before_bytes = cache_file.read_bytes()

    browser = MagicMock()
    browser.load_api_session_meta.return_value = (None, [])
    browser.run_user_cycle.return_value = {"session_ok": False, "fetch_result": None}
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)
    monkeypatch.setattr(login_capacity, "worker_browser_slot", lambda *a, **kw: nullcontext())

    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is False
    assert cache_file.read_bytes() == before_bytes
    assert zhihuishu_store.load_status("alice")["session"] == "need_relogin"
    st = platform_sync.get("alice", "zhihuishu")
    assert st["sync_state"] == "auth_expired"
    assert st["connection_state"] == "needs_reauth"
    assert platform_sync.response_sync("alice", "zhihuishu", has_cache=True)["ui_summary"] == "智慧树需要重新登录"


def test_zhs_fault7_and_fault8_disconnect_mid_sync_and_out_of_order_attempts(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    zhihuishu_store.save_cache("alice", [{"id": "zhs_init", "title": "初始"}], fetched_at=1000.0)
    cache_file = u_dir / "zhihuishu_cache.json"
    init_bytes = cache_file.read_bytes()

    # Fault #7: Disconnect mid-sync bumps connection_revision -> writeback rejected, cache untouched
    meta = [{"course": "普通化学", "recruitAndCourseId": "100", "classId": "1"}]
    browser = MagicMock()
    browser.load_api_session_meta.return_value = ([{"name": "CASLOGC", "value": "abc"}], meta)

    def disconnect_mid_api(cookies, course_meta):
        zhihuishu_store.reset_status("alice")
        return zhihuishu_browser.AssignmentFetchResult([{"id": "zhs_late", "title": "迟到"}], ok=True)

    browser.fetch_assignments_via_api.side_effect = disconnect_mid_api
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)
    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is False
    assert cache_file.read_bytes() == init_bytes

    # Fault #8: Out-of-order concurrent sync completions (seq2 commits first -> seq1 rejected cleanly)
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    seq1, started1 = platform_sync.begin_sync_attempt()
    seq2, started2 = platform_sync.begin_sync_attempt()

    browser2 = MagicMock()
    browser2.load_api_session_meta.return_value = ([{"name": "CASLOGC", "value": "abc"}], meta)
    browser2.fetch_assignments_via_api.return_value = zhihuishu_browser.AssignmentFetchResult(
        [{"id": "zhs_new2", "title": "最新同步", "course": "普通化学", "course_id": "100/1"}],
        ok=True,
        sync_state="complete_success",
    )
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser2, raising=False)
    assert zhihuishu_worker.run_scheduled_cycle("alice", now=6000.0, force_fetch=True, attempt_seq=seq2, attempt_started_at=started2) is True
    assert [it["id"] for it in zhihuishu_store.load_cache("alice")["items"]] == ["zhs_new2"]

    browser2.fetch_assignments_via_api.return_value = zhihuishu_browser.AssignmentFetchResult(
        [{"id": "zhs_old1", "title": "旧同步", "course": "普通化学", "course_id": "100/1"}],
        ok=True,
        sync_state="complete_success",
    )
    assert zhihuishu_worker.run_scheduled_cycle("alice", now=6500.0, force_fetch=True, attempt_seq=seq1, attempt_started_at=started1) is False
    assert [it["id"] for it in zhihuishu_store.load_cache("alice")["items"]] == ["zhs_new2"]
    assert platform_sync.get("alice", "zhihuishu")["last_attempt_seq"] == seq2


def test_zhs_fault9_and_fault10_reopened_submitted_and_30d_retention_drop(isolated_data, monkeypatch):
    _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    now_ts = FIXED_NOW.timestamp()
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 0})
    zhihuishu_store.save_cache(
        "alice",
        [
            {"id": "zhs_reopen", "course": "普通化学", "course_id": "100/1", "title": "重开任务", "remote_status": "submitted", "due_ts": "2026-07-12T23:59:00+08:00"},
            {"id": "zhs_recent", "course": "普通化学", "course_id": "100/1", "title": "临时消失", "remote_status": "pending", "due_ts": "2026-07-01T23:59:00+08:00"},
            {"id": "zhs_ancient", "course": "普通化学", "course_id": "100/1", "title": "超期30天", "remote_status": "pending", "due_ts": "2026-05-01T23:59:00+08:00"},
        ],
        fetched_at=now_ts - 3600,
    )
    zhihuishu_store.update_state("alice", "uncomplete", "zhs_reopen")

    meta = [{"course": "普通化学", "recruitAndCourseId": "100", "classId": "1"}]
    browser = MagicMock()
    browser.load_api_session_meta.return_value = ([{"name": "CASLOGC", "value": "abc"}], meta)
    browser.fetch_assignments_via_api.return_value = zhihuishu_browser.AssignmentFetchResult(
        [],
        ok=True,
        succeeded_courses=["普通化学"],
        confirmed_scopes=[{"id": "100/1", "name": "普通化学", "status": "confirmed"}],
        directory_confirmed=True,
        expected_scope_count=1,
    )
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)

    assert zhihuishu_worker.run_scheduled_cycle("alice", now=now_ts, force_fetch=True) is True
    by_id = {it["id"]: it for it in zhihuishu_store.load_cache("alice")["items"]}
    assert "zhs_reopen" in by_id and by_id["zhs_reopen"]["missing_streak"] == 1
    assert "zhs_recent" in by_id and by_id["zhs_recent"]["retained_after_upstream_drop"] is True
    assert "zhs_ancient" not in by_id
    assert platform_sync.get("alice", "zhihuishu")["item_counts"]["retained"] == 2

    projected = project_platform_items(list(by_id.values()), zhihuishu_store.load_state("alice"), today_iso="2026-07-09")
    assert next(t for t in projected if t.raw["id"] == "zhs_reopen").state.status == "pending"


# =====================================================================
# platform_http END-TO-END INTEGRATION (cached_assignments + start_refresh)
# =====================================================================


@pytest.mark.parametrize("platform_name", ["zhixuemeng", "ketangpai"])
def test_platform_http_start_refresh_commits_6_states_and_course_id_filtering(isolated_data, monkeypatch, platform_name):
    u_dir = _register_alice(isolated_data)
    with http_sync._lock:
        http_sync._platforms.pop(platform_name, None)

    if platform_name == "zhixuemeng":
        tok = _fake_jwt("zxm_alice")
        zhixuemeng_client._save_token("alice", tok)
        monkeypatch.setattr(
            zhixuemeng_client,
            "_http_get",
            lambda session, url, **kw: (
                FakeResp(json_data={"success": True, "result": {"records": [{"courseCode": "C1", "courseName": "高数"}]}})
                if "/eduCourseUser/list" in url
                else FakeResp(json_data={"success": True, "result": {"records": [{"id": "10", "title": "作业10", "endTime": "2099-07-15 23:59:00"}]}})
            ),
        )
        expected_course = "C1"
        expected_id = "zxm_10"
    else:
        ketangpai_client._save_token("alice", "tok_ktp")
        monkeypatch.setattr(
            ketangpai_client,
            "_http_post",
            lambda session, url, json=None, **kw: (
                FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": [{"id": "C1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"}]}})
                if "/courseApi/simpleLists" in url
                else FakeResp(json_data={"status": 1, "data": {"lists": [{"id": "10", "title": "作业10"}] if (json or {}).get("contenttype") == 4 else [], "pageTotal": 1}})
            ),
        )
        expected_course = "C1"
        expected_id = "ktp_hw_10"

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(http_sync, "_executor", pool)
        assert platform_http.start_refresh("alice", platform_name) is True
        pool.submit(lambda: None).result(timeout=5)

    st = platform_sync.get("alice", platform_name)
    assert st["sync_state"] == "complete_success"
    assert st["directory_confirmed"] is True
    assert st["expected_scope_count"] == 1
    assert st["item_counts"]["added"] == 1
    assert http_sync._platforms[platform_name]["success"] == 1

    # cached_assignments supports course_id filtering and fresh sync_complete=True
    proj = platform_http.cached_assignments("alice", platform_name, course=expected_course)
    assert proj["stale"] is False
    assert proj["sync_complete"] is True
    assert [it["id"] for it in proj["items"]] == [expected_id]
    assert proj["items"][0]["course_id"] == expected_course


# =====================================================================
# REGRESSION TESTS FOR #59 DEFECTS (commit_sync=False & Playwright schema/auth)
# =====================================================================


@pytest.mark.parametrize("platform_name", ["zhixuemeng", "ketangpai"])
def test_commit_sync_false_writes_cache_on_complete_and_protects_on_anomaly(isolated_data, monkeypatch, platform_name):
    u_dir = _register_alice(isolated_data)

    if platform_name == "zhixuemeng":
        tok = _fake_jwt("zxm_alice")
        zhixuemeng_client._save_token("alice", tok)
        cache_file = u_dir / "zhixuemeng_cache.json"
        monkeypatch.setattr(
            zhixuemeng_client,
            "_http_get",
            lambda session, url, **kw: (
                FakeResp(json_data={"success": True, "result": {"records": [{"courseCode": "C1", "courseName": "高数"}]}})
                if "/eduCourseUser/list" in url
                else FakeResp(json_data={"success": True, "result": {"records": [{"id": "55", "title": "直写作业", "endTime": "2099-07-15 23:59:00"}]}})
            ),
        )
        res = zhixuemeng_client.fetch_assignments("alice", force_fetch=True, commit_sync=False)
        assert res["ok"] is True
        assert res["sync_state"] == "complete_success"
        assert [it["id"] for it in read_json_file(cache_file, {})["items"]] == ["zxm_55"]
        assert platform_sync.get("alice", "zhixuemeng")["last_attempt_at"] is None

        before = cache_file.read_bytes()
        monkeypatch.setattr(zhixuemeng_client, "_http_get", lambda *a, **kw: FakeResp(text=LOGIN_HTML, content_type="text/html"))
        res_bad = zhixuemeng_client.fetch_assignments("alice", force_fetch=True, commit_sync=False)
        assert res_bad["sync_state"] == "schema_anomaly"
        assert cache_file.read_bytes() == before
    else:
        ketangpai_client._save_token("alice", "tok_ktp")
        cache_file = u_dir / "ketangpai_cache.json"
        monkeypatch.setattr(
            ketangpai_client,
            "_http_post",
            lambda session, url, json=None, **kw: (
                FakeResp(json_data={"status": 1, "data": {"toplists": [], "lists": [{"id": "C1", "coursename": "软工", "fixTerm": "202620271", "classending": "0"}]}})
                if "/courseApi/simpleLists" in url
                else FakeResp(json_data={"status": 1, "data": {"lists": [{"id": "55", "title": "直写作业"}] if (json or {}).get("contenttype") == 4 else [], "pageTotal": 1}})
            ),
        )
        res = ketangpai_client.fetch_assignments("alice", force_fetch=True, commit_sync=False)
        assert res["ok"] is True
        assert res["sync_state"] == "complete_success"
        assert [it["id"] for it in read_json_file(cache_file, {})["items"]] == ["ktp_hw_55"]
        assert platform_sync.get("alice", "ketangpai")["last_attempt_at"] is None

        before = cache_file.read_bytes()
        monkeypatch.setattr(ketangpai_client, "_http_post", lambda *a, **kw: FakeResp(text=LOGIN_HTML, content_type="text/html"))
        res_bad = ketangpai_client.fetch_assignments("alice", force_fetch=True, commit_sync=False)
        assert res_bad["sync_state"] == "schema_anomaly"
        assert cache_file.read_bytes() == before


def test_zhihuishu_playwright_mode_schema_anomaly_and_passport_redirect_auth_expired(isolated_data, monkeypatch):
    u_dir = _register_alice(isolated_data)
    platform_sync.mark_connected("alice", "zhihuishu")
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    zhihuishu_store.save_cache("alice", [{"id": "zhs_old", "title": "旧作业"}], fetched_at=1000.0)
    cache_file = u_dir / "zhihuishu_cache.json"
    before_bytes = cache_file.read_bytes()

    monkeypatch.setattr(zhihuishu_browser.time, "sleep", lambda _: None)
    monkeypatch.setattr(zhihuishu_browser, "_wait_for_spa", lambda _: None)
    monkeypatch.setattr(zhihuishu_browser, "_click_homework_task_type", lambda _: None)
    monkeypatch.setattr(zhihuishu_browser, "_click_text", lambda *a, **kw: True)
    monkeypatch.setattr(zhihuishu_browser, "_open_task_tab", lambda *a, **kw: True)

    course_links = [{
        "href": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/knowledgeStudy/100/1",
        "task_url": "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/100/1",
        "course": "普通化学",
    }]
    monkeypatch.setattr(zhihuishu_browser, "_collect_smart_course_links", lambda _: course_links)

    class _ExpectCtx:
        def __init__(self, resp):
            self.value = resp

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _FakePWResp:
        def __init__(self, status=200, payload=None, text=None, headers=None):
            self.status = status
            self._payload = payload
            self._text = text
            self.headers = headers or {"Content-Type": "application/json"}

        def json(self):
            if self._payload is None:
                return json.loads(self._text or "")
            return self._payload

        def text(self):
            return self._text if self._text is not None else json.dumps(self._payload)

    class _FakeCoursePage:
        def __init__(self, url, responses):
            self.url = url
            self._responses = iter(responses)
            self.context = MagicMock()

        def expect_response(self, predicate, timeout=8000):
            return _ExpectCtx(next(self._responses))

        def goto(self, *a, **kw):
            pass

        def close(self):
            pass

    # 1. Renamed ID, renamed title, missing data, and HTTP 200 HTML login in Playwright mode -> ALL schema_anomaly!
    for bad_resp in (
        _FakePWResp(200, payload={"code": 200, "data": [{"renamedId": "x1", "title": "HW1"}]}),
        _FakePWResp(200, payload={"code": 200, "data": [{"id": "x1", "renamedTitle": "HW1"}]}),
        _FakePWResp(200, payload={"code": 200, "records": []}),
        _FakePWResp(200, payload=None, text=LOGIN_HTML, headers={"Content-Type": "text/html"}),
    ):
        course_page = _FakeCoursePage(
            "https://ai-smart-course-student-pro.zhihuishu.com/singleCourse/taskAndExam/100/1",
            [bad_resp, bad_resp],
        )
        root_page = MagicMock(url=zhihuishu_browser.ASSIGNMENTS_URL)
        monkeypatch.setattr(zhihuishu_browser, "_click_course_link", lambda p, href, cp=course_page: cp)

        res = zhihuishu_browser._fetch_assignments_page(root_page, "alice", already_on_assignments_page=True)
        assert res.ok is False
        assert res.sync_state == "schema_anomaly"
        assert res.anomaly_code is not None
        assert res.unconfirmed_scopes[0]["error_code"] != "task_response_missing"

    # 2. All courses redirecting to passport mid-scrape -> auth_expired, worker marks need_relogin & protects cache!
    passport_page = _FakeCoursePage("https://passport.zhihuishu.com/login?service=x", [])
    root_page = MagicMock(url=zhihuishu_browser.ASSIGNMENTS_URL)
    monkeypatch.setattr(zhihuishu_browser, "_click_course_link", lambda p, href: passport_page)
    auth_res = zhihuishu_browser._fetch_assignments_page(root_page, "alice", already_on_assignments_page=True)
    assert auth_res.ok is False
    assert auth_res.sync_state == "auth_expired"
    assert auth_res.error_code == "needs_reauth"

    browser = MagicMock()
    browser.load_api_session_meta.return_value = (None, [])
    browser.run_user_cycle.return_value = {"session_ok": True, "fetch_result": auth_res}
    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", browser, raising=False)
    monkeypatch.setattr(login_capacity, "worker_browser_slot", lambda *a, **kw: nullcontext())

    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is False
    assert cache_file.read_bytes() == before_bytes
    assert zhihuishu_store.load_status("alice")["session"] == "need_relogin"
    st = platform_sync.get("alice", "zhihuishu")
    assert st["sync_state"] == "auth_expired"
    assert st["connection_state"] == "needs_reauth"
