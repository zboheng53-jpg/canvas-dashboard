"""Stage R3 Step 2A: 3-Platform × 10-Fault Sync Credibility Matrix (Canvas, Haoke, Tongji OJ).

Covers all 30 matrix cells (with explicit structural N/A justification verified where inapplicable):
  1. HTTP 200 login HTML -> schema_anomaly (or auth_expired after failed OJ auto-reauth), cache protected
  2. Empty list trustworthiness (complete_empty vs directory/envelope failure directory_confirmed=False)
  3. Single course failure -> partial_success, confirmed updated, failed retained without advancing
     missing_streak or last_complete_sync_at, 1st failure immediately unconfirmed
  4. Mid-pagination / truncated HTML failure -> unconfirmed & cache protected
  5. Renamed fields / shifted HTML columns -> schema_anomaly, zero silent drop
  6. Password reauth failure (5xx/network transient vs invalid creds/CAPTCHA/2FA/403 auth_expired)
  7. Disconnect mid-sync -> connection_revision / revision_check aborts stale writeback (including OJ!)
  8. Out-of-order concurrent sync completions -> attempt_seq rejects stale earlier sync
  9. Upstream submitted + local reopened -> stays pending & retained (OJ read-only remote_status=unknown)
 10. Temporary upstream drop -> 30-day retention, missing_streak, MergeReport item_counts
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
import json
from unittest.mock import MagicMock, Mock

import pytest
import requests

import auth
import canvas_auth
import haoke_client
import platform_sync
import sync_credibility
import tongji_oj_client
import user_paths
from platform_state import project_platform_items
from storage import read_json_file, write_json_file
from time_semantics import now_shanghai


# =====================================================================
# Shared Helpers & Fixtures
# =====================================================================


@pytest.fixture
def alice(isolated_data, monkeypatch):
    ok, err = auth.register("alice", "password123")
    assert ok, err
    monkeypatch.setattr(haoke_client, "_token_cache", {})
    monkeypatch.setattr(tongji_oj_client, "_cookie_cache", {})
    monkeypatch.setattr(tongji_oj_client, "_pending_iam_sessions", {})
    monkeypatch.setattr(tongji_oj_client, "_refresh_jobs", {})
    return user_paths.user_dir("alice")


class FakeHttpResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        text: str = "",
        json_payload=None,
        headers: dict | None = None,
        url: str = "",
    ):
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.url = url
        if json_payload is not None and not text:
            self.text = json.dumps(json_payload, ensure_ascii=False)
        else:
            self.text = text
        self.content = self.text.encode("utf-8")
        self._json_payload = json_payload

    def json(self):
        if self._json_payload is not None:
            return self._json_payload
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err


LOGIN_HTML_PAGE = (
    "<!DOCTYPE html><html><head><title>统一身份认证登录</title></head>"
    "<body><form action='/cas/login' method='post'>"
    "<input name='username'/><input type='password' name='password'/>"
    "</form></body></html>"
)


def _make_ical(*events: tuple[str, str, str, str]) -> str:
    """Build valid VCALENDAR from (uid, summary, assignment_id, dtstart_utc) tuples."""
    blocks = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Canvas//EN"]
    for uid, summary, aid, dtstart in events:
        blocks.extend([
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"SUMMARY:{summary}",
            "DESCRIPTION:Course: 自动控制",
            f"URL:https://canvas.tongji.edu.cn/courses/1/assignments/{aid}#assignment_{aid}",
            f"DTSTART:{dtstart}",
            "END:VEVENT",
        ])
    blocks.append("END:VCALENDAR")
    return "\r\n".join(blocks) + "\r\n"


def _oj_course_html(cid: str, name: str, rows_html: str) -> str:
    return (
        f'<h2 id="course_btn" data-id="{cid}"><a>{cid}: {name}</a></h2>'
        f'<div id="course{cid}"><table class="sharif_table">'
        "<thead><tr><th>Name</th><th>Plan</th><th>Problems</th><th>Subs</th>"
        "<th>Coef</th><th>Start</th><th>Finish</th><th>Status</th></tr></thead>"
        f"<tbody>{rows_html}</tbody></table></div>"
    )


def _oj_row_html(title: str, aid: str, problems: int = 3, finish: str = "2099-10-08 23:59:59", status: str = "Open") -> str:
    return (
        f"<tr><td>{title}</td><td>Default</td>"
        f'<td><a href="https://oj.tongji.edu.cn/index.php/assignments/problems_list/{aid}">{problems} problems</a></td>'
        f"<td>10 submissions</td><td>100%</td><td>2026-09-01 00:00:00</td>"
        f"<td>{finish}</td><td>{status}</td></tr>"
    )


def _oj_page(*sections: str, include_community: bool = True, closed_html: bool = True) -> str:
    body = ""
    if include_community:
        body += '<h2 id="course_btn" data-id="1"><a>1: community</a></h2><div id="course1"><table></table></div>'
    body += "".join(sections)
    head = "<!DOCTYPE html><html><head><title>Assignments</title></head><body><div id='main_container'>"
    tail = "</div></body></html>" if closed_html else "</div>"
    return head + body + tail


# =====================================================================
# PLATFORM 1: CANVAS (10 Fault Matrix Cells)
# =====================================================================


def test_canvas_f1_http_200_login_html_schema_anomaly_protects_cache(alice, monkeypatch):
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/tok.ics")[0]

    # Seed valid baseline sync
    valid_ics = _make_ical(("u1", "实验一", "101", "20990710T010000Z"))
    seen_redirects = []

    def ok_get(url, **kw):
        seen_redirects.append(kw.get("allow_redirects"))
        return FakeHttpResponse(status_code=200, text=valid_ics, headers={"Content-Type": "text/calendar"})

    monkeypatch.setattr(canvas_auth.requests, "get", ok_get)
    res0 = canvas_auth.fetch_canvas_planner("alice")
    assert res0["ok"] is True and res0["sync_state"] == "complete_success"
    assert seen_redirects == [False]
    cache_file = alice / "canvas_cache.json"
    cache_before = cache_file.read_bytes()
    prior_complete = platform_sync.get("alice", "canvas")["last_complete_sync_at"]
    assert prior_complete is not None

    # Fault 1: HTTP 200 HTML login page -> schema_anomaly, cache strictly untouched
    monkeypatch.setattr(
        canvas_auth.requests,
        "get",
        lambda url, **kw: FakeHttpResponse(status_code=200, text=LOGIN_HTML_PAGE, headers={"Content-Type": "text/html"}),
    )
    res_bg = canvas_auth._run_background_refresh("alice")
    assert res_bg["ok"] is False and res_bg["sync_state"] == "schema_anomaly"
    assert res_bg["code"] == "http_200_html_login"
    assert cache_file.read_bytes() == cache_before

    st = platform_sync.get("alice", "canvas")
    assert st["sync_state"] == "schema_anomaly"
    assert st["anomaly_code"] == "http_200_html_login"
    assert st["directory_confirmed"] is False
    assert st["expected_scope_count"] is None
    assert st["last_complete_sync_at"] == prior_complete

    ev = sync_credibility.evaluate_platform("canvas", st, has_cache=True)
    assert ev["is_confirmed"] is False
    assert ev["ui_badge"] == "数据异常"

    # Direct fetch also protects cache and surfaces schema_anomaly
    res_fg = canvas_auth.fetch_canvas_planner("alice")
    assert res_fg["cached"] is True and res_fg["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == cache_before


def test_canvas_f2_empty_vcalendar_complete_empty_vs_invalid_envelope(alice, monkeypatch):
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/tok.ics")[0]

    # (a) Valid empty VCALENDAR -> complete_empty, directory_confirmed=True, expected_scope_count=1
    empty_ics = _make_ical()
    monkeypatch.setattr(
        canvas_auth.requests,
        "get",
        lambda url, **kw: FakeHttpResponse(status_code=200, text=empty_ics),
    )
    res = canvas_auth.fetch_canvas_planner("alice")
    assert res["ok"] is True and res["sync_state"] == "complete_empty" and res["data"] == []
    st = platform_sync.get("alice", "canvas")
    assert st["sync_state"] == "complete_empty"
    assert st["directory_confirmed"] is True
    assert st["expected_scope_count"] == 1
    assert st["confirmed_scopes"] == [{"id": "feed", "name": "Canvas 日历馈送"}]
    assert st["last_complete_sync_at"] is not None
    assert st["calendar_eligible"] is True

    # (b) Empty body (not VCALENDAR) -> schema_anomaly, directory_confirmed=False, expected_scope_count=None
    prior_complete = st["last_complete_sync_at"]
    monkeypatch.setattr(
        canvas_auth.requests,
        "get",
        lambda url, **kw: FakeHttpResponse(status_code=200, text="   "),
    )
    res_empty_body = canvas_auth.fetch_canvas_planner("alice")
    assert res_empty_body["sync_state"] == "schema_anomaly"
    st2 = platform_sync.get("alice", "canvas")
    assert st2["sync_state"] == "schema_anomaly"
    assert st2["anomaly_code"] == "empty_ical_body"
    assert st2["directory_confirmed"] is False
    assert st2["expected_scope_count"] is None
    assert st2["last_complete_sync_at"] == prior_complete


def test_canvas_f3_f4_f5_single_feed_truncated_and_malformed_ical_protect_cache(alice, monkeypatch):
    """Canvas is a single-feed source (F3 multi-course & F4 pagination N/A; verify 1-scope failure,
    F4 truncated iCal envelope, and F5 malformed non-iCal payload all protect cache).
    """
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/tok.ics")[0]

    valid_ics = _make_ical(("u1", "作业A", "201", "20990710T010000Z"))
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=200, text=valid_ics))
    assert canvas_auth.fetch_canvas_planner("alice")["ok"] is True
    cache_file = alice / "canvas_cache.json"
    cache_before = cache_file.read_bytes()
    prior_complete = platform_sync.get("alice", "canvas")["last_complete_sync_at"]

    # F3 (1-feed scope failure via 503): marks single feed unconfirmed without advancing last_complete_sync_at
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=503, text="err"))
    canvas_auth._run_background_refresh("alice")
    st_503 = platform_sync.get("alice", "canvas")
    assert st_503["sync_state"] == "transient_failure"
    assert st_503["scope_kind"] == "feed"
    assert st_503["unconfirmed_scopes"][0]["id"] == "feed"
    assert st_503["last_complete_sync_at"] == prior_complete
    assert cache_file.read_bytes() == cache_before

    # F4 (truncated iCal without END:VCALENDAR): schema_anomaly, cache untouched
    truncated_ics = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nSUMMARY:Cut off"
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=200, text=truncated_ics))
    canvas_auth._run_background_refresh("alice")
    st_trunc = platform_sync.get("alice", "canvas")
    assert st_trunc["sync_state"] == "schema_anomaly"
    assert st_trunc["anomaly_code"] == "truncated_ical_feed"
    assert st_trunc["last_complete_sync_at"] == prior_complete
    assert cache_file.read_bytes() == cache_before

    # F5 (malformed non-iCal JSON payload): schema_anomaly, cache untouched
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=200, text='{"moved": true}'))
    canvas_auth._run_background_refresh("alice")
    st_bad = platform_sync.get("alice", "canvas")
    assert st_bad["sync_state"] == "schema_anomaly"
    assert st_bad["anomaly_code"] == "invalid_ical_envelope"
    assert cache_file.read_bytes() == cache_before


def test_canvas_f6_auth_expired_vs_transient_5xx_no_password_reauth(alice, monkeypatch):
    """Canvas feed URL has no password auto-reauth (N/A); 401/403 -> auth_expired, 5xx -> transient_failure."""
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/tok.ics")[0]
    cache_file = alice / "canvas_cache.json"
    write_json_file(cache_file, [{"id": "canvas:assignment:1", "title": "保留项"}])
    before = cache_file.read_bytes()
    platform_sync.mark_connected("alice", "canvas")

    # 503 -> transient_failure, stays connected
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=503, text="down"))
    res_503 = canvas_auth._run_background_refresh("alice")
    assert res_503["sync_state"] == "transient_failure"
    assert platform_sync.get("alice", "canvas")["connection_state"] == "connected"
    assert cache_file.read_bytes() == before

    # 401 -> auth_expired, needs_reauth, cache untouched
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=401, text="denied"))
    res_401 = canvas_auth._run_background_refresh("alice")
    assert res_401["needs_reauth"] is True and res_401["sync_state"] == "auth_expired"
    st = platform_sync.get("alice", "canvas")
    assert st["sync_state"] == "auth_expired" and st["connection_state"] == "needs_reauth"
    assert cache_file.read_bytes() == before


def test_canvas_f7_f8_disconnect_mid_sync_and_out_of_order_attempt_seq(alice, monkeypatch):
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/tok.ics")[0]
    cache_file = alice / "canvas_cache.json"

    # F7: disconnect mid-sync during DIRECT fetch_canvas_planner -> writeback aborted!
    def disconnect_during_get(url, **kw):
        canvas_auth.remove_feed_url("alice")
        return FakeHttpResponse(status_code=200, text=_make_ical(("u1", "幽灵任务", "301", "20990710T010000Z")))

    monkeypatch.setattr(canvas_auth.requests, "get", disconnect_during_get)
    res_disc = canvas_auth.fetch_canvas_planner("alice")
    assert res_disc["committed"] is False and res_disc["reason"] == "revision_changed"
    assert not cache_file.exists()
    assert platform_sync.get("alice", "canvas")["last_attempt_at"] is None

    # Reconnect and test F8: out-of-order concurrent completions rejected by attempt_seq
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/tok2.ics")[0]
    seq_old, ts_old = platform_sync.begin_sync_attempt()
    seq_new, ts_new = platform_sync.begin_sync_attempt()

    monkeypatch.setattr(
        canvas_auth.requests,
        "get",
        lambda *a, **kw: FakeHttpResponse(status_code=200, text=_make_ical(("new", "新作业", "402", "20990715T010000Z"))),
    )
    res_new = canvas_auth.fetch_canvas_planner("alice", attempt_seq=seq_new, attempt_started_at=ts_new)
    assert res_new["ok"] is True
    assert platform_sync.get("alice", "canvas")["last_attempt_seq"] == seq_new

    monkeypatch.setattr(
        canvas_auth.requests,
        "get",
        lambda *a, **kw: FakeHttpResponse(status_code=200, text=_make_ical(("old", "旧作业", "401", "20990710T010000Z"))),
    )
    res_old = canvas_auth.fetch_canvas_planner("alice", attempt_seq=seq_old, attempt_started_at=ts_old)
    assert res_old["committed"] is False and res_old["reason"] == "stale_attempt"
    saved_ids = [it["id"] for it in read_json_file(cache_file, [])]
    assert saved_ids == ["canvas:assignment:402"]
    assert platform_sync.get("alice", "canvas")["last_attempt_seq"] == seq_new


def test_canvas_f9_f10_reopened_local_state_temporary_drop_and_merge_item_counts(alice, monkeypatch):
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/tok.ics")[0]
    future_1 = (now_shanghai() + timedelta(days=5)).strftime("%Y%m%dT010000Z")
    future_2 = (now_shanghai() + timedelta(days=6)).strftime("%Y%m%dT010000Z")

    # Sync 1: 2 items -> item_counts total=2, added=2, retained=0
    ics1 = _make_ical(("u1", "作业1", "501", future_1), ("u2", "作业2", "502", future_2))
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=200, text=ics1))
    assert canvas_auth.fetch_canvas_planner("alice")["ok"] is True
    st1 = platform_sync.get("alice", "canvas")
    assert st1["item_counts"] == {"total": 2, "added": 2, "retained": 0, "preserved_unconfirmed": 0}

    # F9: complete then reopen item 501 locally -> stays pending even if dropped upstream
    canvas_auth.update_state("alice", "complete", "canvas:assignment:501")
    canvas_auth.update_state("alice", "uncomplete", "canvas:assignment:501")

    # F10: Sync 2 drops 501 temporarily and adds 503 -> 501 retained with missing_streak=1
    ics2 = _make_ical(("u2", "作业2", "502", future_2), ("u3", "作业3", "503", future_2))
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: FakeHttpResponse(status_code=200, text=ics2))
    res2 = canvas_auth.fetch_canvas_planner("alice")
    by_id = {it["id"]: it for it in res2["data"]}
    assert set(by_id) == {"canvas:assignment:501", "canvas:assignment:502", "canvas:assignment:503"}
    assert by_id["canvas:assignment:501"]["retained_after_upstream_drop"] is True
    assert by_id["canvas:assignment:501"]["missing_streak"] == 1
    st2 = platform_sync.get("alice", "canvas")
    assert st2["item_counts"] == {"total": 3, "added": 1, "retained": 1, "preserved_unconfirmed": 0}

    # Verify projected task state for reopened 501 is still pending
    projected = {p.raw["id"]: p for p in project_platform_items(res2["data"], canvas_auth.load_state("alice"))}
    assert projected["canvas:assignment:501"].state.status == "pending"


# =====================================================================
# PLATFORM 2: HAOKE (10 Fault Matrix Cells)
# =====================================================================


def test_haoke_f1_http_200_login_html_in_login_courses_and_tasks_protects_cache(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    cache_file = alice / "haoke_cache.json"
    write_json_file(cache_file, [{"id": 10, "title": "旧好课作业", "course": "高数", "course_id": "c1"}])
    before = cache_file.read_bytes()

    # (a) HTTP 200 HTML login page in _login (getRsaKey) -> schema_anomaly, cache protected
    sess_login = Mock()
    sess_login.headers = {}
    sess_login.post.return_value = FakeHttpResponse(status_code=200, text=LOGIN_HTML_PAGE, headers={"Content-Type": "text/html"})
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(sess_login))
    res_a = haoke_client._run_background_refresh("alice")
    assert res_a["sync_state"] == "schema_anomaly" and res_a["code"] == "http_200_html_login"
    assert cache_file.read_bytes() == before
    st_a = platform_sync.get("alice", "haoke")
    assert st_a["sync_state"] == "schema_anomaly" and st_a["anomaly_code"] == "http_200_html_login"

    # (b) HTTP 200 HTML login page in listMyClass -> schema_anomaly, cache protected
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "tok")
    sess_courses = Mock()
    sess_courses.headers = {}
    sess_courses.post.return_value = FakeHttpResponse(status_code=200, text=LOGIN_HTML_PAGE, headers={"Content-Type": "text/html"})
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(sess_courses))
    res_b = haoke_client._run_background_refresh("alice")
    assert res_b["sync_state"] == "schema_anomaly" and res_b["code"] == "http_200_html_login"
    assert cache_file.read_bytes() == before

    # (c) HTTP 200 HTML login page in listTask -> schema_anomaly, cache protected
    def post_html_task(url, **kw):
        if url.endswith("/listMyClass"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"teachClassResponseList": [{"classId": "c1", "className": "高数"}]}})
        return FakeHttpResponse(status_code=200, text=LOGIN_HTML_PAGE, headers={"Content-Type": "text/html"})

    sess_tasks = Mock()
    sess_tasks.headers = {}
    sess_tasks.post.side_effect = post_html_task
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(sess_tasks))
    res_c = haoke_client._run_background_refresh("alice")
    assert res_c["sync_state"] == "schema_anomaly" and res_c["code"] == "http_200_html_login"
    assert cache_file.read_bytes() == before


def test_haoke_f2_empty_courses_complete_empty_vs_directory_failure(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "tok")
    cache_file = alice / "haoke_cache.json"

    # (a) Legitimate empty teachClassResponseList: [] -> complete_empty, directory_confirmed=True, expected_scope_count=0
    sess = Mock()
    sess.headers = {}
    sess.post.return_value = FakeHttpResponse(json_payload={"code": 200, "data": {"teachClassResponseList": []}})
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(sess))
    res_empty = haoke_client._run_background_refresh("alice")
    assert res_empty["ok"] is True and res_empty["sync_state"] == "complete_empty"
    st_empty = platform_sync.get("alice", "haoke")
    assert st_empty["sync_state"] == "complete_empty"
    assert st_empty["directory_confirmed"] is True
    assert st_empty["expected_scope_count"] == 0
    prior_complete = st_empty["last_complete_sync_at"]
    assert prior_complete is not None

    # Seed cache then fail listMyClass with HTTP 503 -> transient_failure, directory_confirmed=False, expected_scope_count=None!
    write_json_file(cache_file, [{"id": 10, "title": "保留项", "course": "高数", "course_id": "c1"}])
    before = cache_file.read_bytes()
    sess.post.return_value = FakeHttpResponse(status_code=503, text="unavailable")
    res_fail = haoke_client._run_background_refresh("alice")
    assert res_fail["cached"] is True
    assert cache_file.read_bytes() == before
    st_fail = platform_sync.get("alice", "haoke")
    assert st_fail["sync_state"] == "transient_failure"
    assert st_fail["directory_confirmed"] is False
    assert st_fail["expected_scope_count"] is None
    assert st_fail["last_complete_sync_at"] == prior_complete

    # listMyClass missing teachClassResponseList -> schema_anomaly, directory_confirmed=False, expected_scope_count=None
    sess.post.return_value = FakeHttpResponse(json_payload={"code": 200, "data": {}})
    res_bad = haoke_client._run_background_refresh("alice")
    assert res_bad["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == before
    st_bad = platform_sync.get("alice", "haoke")
    assert st_bad["sync_state"] == "schema_anomaly"
    assert st_bad["directory_confirmed"] is False
    assert st_bad["expected_scope_count"] is None


def test_haoke_f3_single_course_failure_partial_success_scopes_and_retention(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "tok")
    cache_file = alice / "haoke_cache.json"
    old_b = {"id": 20, "title": "线代旧作业", "course": "线代", "course_id": "cB", "missing_streak": 2, "last_seen_at": "2026-07-01T00:00:00Z"}
    write_json_file(cache_file, [old_b])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    prior_complete = platform_sync.get("alice", "haoke")["last_complete_sync_at"]

    def post_partial(url, json=None, **kw):
        if url.endswith("/listMyClass"):
            return FakeHttpResponse(json_payload={
                "code": 200,
                "data": {"teachClassResponseList": [
                    {"classId": "cA", "className": "高数"},
                    {"classId": "cB", "className": "线代"},
                ]},
            })
        if json["classId"] == "cB":
            return FakeHttpResponse(status_code=503, text="timeout")
        rows = [{"taskId": 11, "taskName": "高数新作业"}] if url.endswith("/listTask") else []
        return FakeHttpResponse(json_payload={"code": 200, "data": {"rowList": rows}})

    sess = Mock()
    sess.headers = {}
    sess.post.side_effect = post_partial
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(sess))

    res = haoke_client._run_background_refresh("alice")
    assert res["sync_complete"] is False and res["partial"] is True
    saved = {it["id"]: it for it in read_json_file(cache_file, [])}
    assert saved[20] == old_b  # missing_streak NOT incremented
    assert saved[11]["title"] == "高数新作业"

    st = platform_sync.get("alice", "haoke")
    assert st["sync_state"] == "partial_success"
    assert st["directory_confirmed"] is True
    assert st["expected_scope_count"] == 2
    assert st["confirmed_scopes"] == [{"id": "cA", "name": "高数"}]
    assert len(st["unconfirmed_scopes"]) == 1
    assert st["unconfirmed_scopes"][0]["id"] == "cB"
    assert st["unconfirmed_scopes"][0]["name"] == "线代"
    assert st["unconfirmed_scopes"][0].get("error_code")
    assert st["error_message"] and "线代" in st["error_message"]
    assert st["last_complete_sync_at"] == prior_complete
    assert st["item_counts"]["preserved_unconfirmed"] == 1

    ev = sync_credibility.evaluate_platform("haoke", st, has_cache=True)
    assert ev["is_confirmed"] is False and ev["credibility"] == "partial"


def test_haoke_f4_mid_pagination_failure_and_cap_preserve_course_cache(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "tok")
    cache_file = alice / "haoke_cache.json"

    # (a) Multi-page complete success across 2 pages (total=3)
    def post_two_pages(url, json=None, **kw):
        if url.endswith("/listMyClass"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"teachClassResponseList": [{"classId": "c1", "className": "算法"}]}})
        if url.endswith("/listEasyTask"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"rowList": [], "total": 0}})
        page_no = (json.get("page") or {}).get("pageNo", 1)
        if page_no == 1:
            return FakeHttpResponse(json_payload={"code": 200, "data": {
                "rowList": [{"taskId": 1, "taskName": "P1-1"}, {"taskId": 2, "taskName": "P1-2"}],
                "total": 3, "pages": 2,
            }})
        return FakeHttpResponse(json_payload={"code": 200, "data": {
            "rowList": [{"taskId": 3, "taskName": "P2-1"}],
            "total": 3, "pages": 2,
        }})

    sess = Mock()
    sess.headers = {}
    sess.post.side_effect = post_two_pages
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(sess))
    res_ok = haoke_client._run_background_refresh("alice")
    assert res_ok["ok"] is True and res_ok["sync_state"] == "complete_success"
    assert {it["id"] for it in read_json_file(cache_file, [])} == {1, 2, 3}

    # (b) Page 2 failure on c2 while c1 succeeds -> c2 marked unconfirmed, old c2 cache preserved!
    old_c2 = {"id": 99, "title": "旧分页作业", "course": "离散", "course_id": "c2"}
    write_json_file(cache_file, [old_c2])

    def post_page2_fail(url, json=None, **kw):
        if url.endswith("/listMyClass"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"teachClassResponseList": [
                {"classId": "c1", "className": "算法"},
                {"classId": "c2", "className": "离散"},
            ]}})
        if url.endswith("/listEasyTask"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"rowList": []}})
        if json["classId"] == "c1":
            return FakeHttpResponse(json_payload={"code": 200, "data": {"rowList": [{"taskId": 10, "taskName": "算法1"}]}})
        page_no = (json.get("page") or {}).get("pageNo", 1)
        if page_no == 1:
            return FakeHttpResponse(json_payload={"code": 200, "data": {
                "rowList": [{"taskId": 201, "taskName": "半页数据"}], "hasNext": True,
            }})
        return FakeHttpResponse(status_code=503, text="page 2 boom")

    sess.post.side_effect = post_page2_fail
    res_p2 = haoke_client._run_background_refresh("alice")
    assert res_p2["sync_state"] == "partial_success"
    saved_ids = {it["id"] for it in read_json_file(cache_file, [])}
    assert 99 in saved_ids and 10 in saved_ids and 201 not in saved_ids
    st_p2 = platform_sync.get("alice", "haoke")
    assert st_p2["sync_state"] == "partial_success"
    assert [s["id"] for s in st_p2["unconfirmed_scopes"]] == ["c2"]

    # (c) Exceeding HAOKE_MAX_PAGES cap -> c2 marked unconfirmed with pagination_limit_exceeded
    monkeypatch.setattr(haoke_client, "HAOKE_MAX_PAGES", 2)

    def post_infinite_pages(url, json=None, **kw):
        if url.endswith("/listMyClass"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"teachClassResponseList": [
                {"classId": "c1", "className": "算法"},
                {"classId": "c2", "className": "离散"},
            ]}})
        if json["classId"] == "c1":
            return FakeHttpResponse(json_payload={"code": 200, "data": {"rowList": []}})
        return FakeHttpResponse(json_payload={"code": 200, "data": {
            "rowList": [{"taskId": 500 + (json.get("page") or {}).get("pageNo", 1), "taskName": "loop"}],
            "hasNext": True,
        }})

    sess.post.side_effect = post_infinite_pages
    haoke_client._run_background_refresh("alice")
    st_cap = platform_sync.get("alice", "haoke")
    assert st_cap["sync_state"] == "partial_success"
    assert st_cap["unconfirmed_scopes"][0]["id"] == "c2"
    assert st_cap["unconfirmed_scopes"][0]["error_code"] == "pagination_limit_exceeded"
    assert 99 in {it["id"] for it in read_json_file(cache_file, [])}


def test_haoke_f5_renamed_task_and_course_fields_schema_anomaly_zero_silent_drop(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "tok")
    cache_file = alice / "haoke_cache.json"
    write_json_file(cache_file, [{"id": 7, "title": "保留作业", "course": "高数", "course_id": "c1"}])
    before = cache_file.read_bytes()

    # (a) Non-empty rowList where taskId was renamed -> schema_anomaly, zero silent drop!
    def post_renamed_task(url, json=None, **kw):
        if url.endswith("/listMyClass"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"teachClassResponseList": [{"classId": "c1", "className": "高数"}]}})
        if url.endswith("/listTask"):
            return FakeHttpResponse(json_payload={"code": 200, "data": {"rowList": [{"newTaskId": 1, "taskName": "改名任务"}]}})
        return FakeHttpResponse(json_payload={"code": 200, "data": {"rowList": []}})

    sess = Mock()
    sess.headers = {}
    sess.post.side_effect = post_renamed_task
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(sess))
    res = haoke_client._run_background_refresh("alice")
    assert res["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == before
    st = platform_sync.get("alice", "haoke")
    assert st["sync_state"] == "schema_anomaly"
    assert st["anomaly_code"] == "schema_missing_required_fields"

    # (b) Non-empty teachClassResponseList where classId/instanceId renamed -> schema_anomaly!
    sess.post.side_effect = lambda url, **kw: FakeHttpResponse(json_payload={
        "code": 200,
        "data": {"teachClassResponseList": [{"renamedCourseKey": "x1", "className": "高数"}]},
    })
    res_c = haoke_client._run_background_refresh("alice")
    assert res_c["sync_state"] == "schema_anomaly"
    assert cache_file.read_bytes() == before
    assert platform_sync.get("alice", "haoke")["directory_confirmed"] is False


def test_haoke_f6_password_reauth_5xx_transient_vs_invalid_creds_auth_expired_retains_cache(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    cache_file = alice / "haoke_cache.json"
    write_json_file(cache_file, [{"id": 55, "title": "缓存不可丢", "course": "OS", "course_id": "c1"}])
    before = cache_file.read_bytes()
    platform_sync.mark_connected("alice", "haoke")

    # (a) Initial login rejected (wrong password / 401) -> auth_expired, returns cached fallback (NOT data:[]!)
    monkeypatch.setattr(haoke_client, "_login", lambda u, p: None)
    res_bad_pwd = haoke_client.fetch_haoke_todos("alice", publish=True)
    assert res_bad_pwd["needs_reauth"] is True and res_bad_pwd["sync_state"] == "auth_expired"
    assert res_bad_pwd["data"] == [{"id": 55, "title": "缓存不可丢", "course": "OS", "course_id": "c1"}]
    assert cache_file.read_bytes() == before
    assert platform_sync.get("alice", "haoke")["sync_state"] == "auth_expired"

    # (b) Token expired during fetch, auto-reauth hits 503 -> transient_failure, stays connected, cache untouched
    platform_sync.mark_connected("alice", "haoke")
    haoke_client._token_cache["alice"] = {
        "token": "stale-tok",
        "expires_at": now_shanghai() + timedelta(hours=1),
        "identity": auth.session_identity("alice"),
        "revision": haoke_client._connection_revision("alice"),
    }
    monkeypatch.setattr(haoke_client, "_fetch_all_todos", lambda tok: (_ for _ in ()).throw(haoke_client.HaokeAuthError("401")))
    monkeypatch.setattr(haoke_client, "_login", lambda u, p: (_ for _ in ()).throw(haoke_client.HaokeApiError("HTTP 503")))
    res_503 = haoke_client._run_background_refresh("alice")
    assert res_503["cached"] is True
    assert cache_file.read_bytes() == before
    st_503 = platform_sync.get("alice", "haoke")
    assert st_503["sync_state"] == "transient_failure"
    assert st_503["connection_state"] == "connected"

    # (c) Token expired during fetch, auto-reauth returns None (invalid password) -> auth_expired + needs_reauth
    haoke_client._token_cache["alice"] = {
        "token": "stale-tok-2",
        "expires_at": now_shanghai() + timedelta(hours=1),
        "identity": auth.session_identity("alice"),
        "revision": haoke_client._connection_revision("alice"),
    }
    monkeypatch.setattr(haoke_client, "_login", lambda u, p: None)
    res_401 = haoke_client._run_background_refresh("alice")
    assert res_401["needs_reauth"] is True and res_401["sync_state"] == "auth_expired"
    assert cache_file.read_bytes() == before
    assert platform_sync.get("alice", "haoke")["connection_state"] == "needs_reauth"


def test_haoke_f7_f8_disconnect_mid_sync_and_out_of_order_attempt_seq(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "tok")
    cache_file = alice / "haoke_cache.json"

    # F7: disconnect mid-sync during direct fetch_haoke_todos -> writeback aborted
    def disconnect_mid_fetch(tok):
        haoke_client.clear_credentials("alice")
        return [{"id": 1, "title": "幽灵好课", "course": "高数", "course_id": "c1", "due_ts": None}]

    monkeypatch.setattr(haoke_client, "_fetch_all_todos", disconnect_mid_fetch)
    res_disc = haoke_client.fetch_haoke_todos("alice", publish=True)
    assert res_disc["committed"] is False and res_disc["reason"] == "revision_changed"
    assert not cache_file.exists()

    # F8: out-of-order concurrent completions rejected by attempt_seq
    haoke_client.save_credentials("alice", "student1", "secret")
    seq_old, ts_old = platform_sync.begin_sync_attempt()
    seq_new, ts_new = platform_sync.begin_sync_attempt()

    monkeypatch.setattr(haoke_client, "_fetch_all_todos", lambda tok: [{"id": 200, "title": "新好课", "course": "高数", "course_id": "c1", "due_ts": None}])
    res_new = haoke_client.fetch_haoke_todos("alice", publish=True, attempt_seq=seq_new, attempt_started_at=ts_new)
    assert res_new["ok"] is True
    assert platform_sync.get("alice", "haoke")["last_attempt_seq"] == seq_new

    monkeypatch.setattr(haoke_client, "_fetch_all_todos", lambda tok: [{"id": 100, "title": "旧好课", "course": "高数", "course_id": "c1", "due_ts": None}])
    res_old = haoke_client.fetch_haoke_todos("alice", publish=True, attempt_seq=seq_old, attempt_started_at=ts_old)
    assert res_old["committed"] is False and res_old["reason"] == "stale_attempt"
    assert [it["id"] for it in read_json_file(cache_file, [])] == [200]
    assert platform_sync.get("alice", "haoke")["last_attempt_seq"] == seq_new


def test_haoke_f9_f10_submitted_reopened_and_temporary_drop_merge_counts(alice, monkeypatch):
    haoke_client.save_credentials("alice", "student1", "secret")
    monkeypatch.setattr(haoke_client, "_get_token", lambda u: "tok")
    due_soon = (now_shanghai() + timedelta(days=3)).isoformat()

    # Sync 1: 2 items (item 1 upstream submitted, item 2 pending)
    monkeypatch.setattr(haoke_client, "_fetch_all_todos", lambda tok: [
        {"id": 1, "title": "已交但重开", "course": "高数", "course_id": "c1", "due_ts": due_soon, "remote_status": "submitted"},
        {"id": 2, "title": "未交作业", "course": "高数", "course_id": "c1", "due_ts": due_soon, "remote_status": "pending"},
    ])
    assert haoke_client.fetch_haoke_todos("alice", publish=True)["ok"] is True
    assert platform_sync.get("alice", "haoke")["item_counts"] == {"total": 2, "added": 2, "retained": 0, "preserved_unconfirmed": 0}

    # F9: user explicitly reopens upstream-submitted item 1
    haoke_client.update_state("alice", "uncomplete", 1)

    # F10: Sync 2 temporarily drops item 1 and item 2, adds item 3 -> BOTH 1 (reopened!) and 2 (pending) retained!
    monkeypatch.setattr(haoke_client, "_fetch_all_todos", lambda tok: [
        {"id": 3, "title": "新增作业", "course": "高数", "course_id": "c1", "due_ts": due_soon, "remote_status": "pending"},
    ])
    res2 = haoke_client.fetch_haoke_todos("alice", publish=True)
    by_id = {it["id"]: it for it in res2["data"]}
    assert set(by_id) == {1, 2, 3}
    assert by_id[1]["retained_after_upstream_drop"] is True and by_id[1]["missing_streak"] == 1
    assert by_id[2]["retained_after_upstream_drop"] is True and by_id[2]["missing_streak"] == 1
    assert platform_sync.get("alice", "haoke")["item_counts"] == {"total": 3, "added": 1, "retained": 2, "preserved_unconfirmed": 0}

    projected = {p.raw["id"]: p for p in project_platform_items(res2["data"], haoke_client.load_state("alice"))}
    assert projected[1].state.status == "pending"


# =====================================================================
# PLATFORM 3: TONGJI OJ (10 Fault Matrix Cells, STRICT READ-ONLY)
# =====================================================================


def test_tongjioj_f1_http_200_login_html_triggers_reauth_and_protects_cache(alice, monkeypatch):
    tongji_oj_client.save_credentials("alice", "2559999", "wrongpwd", login_mode="local", cookies={"shjsession": "old"})
    tongji_oj_client._save_cache_payload("alice", [{"id": "tjoj_1", "title": "保留OJ作业", "course_id": "45"}], [{"id": "45", "name": "算法"}])
    cache_file = alice / "tongjioj_cache.json"
    before = cache_file.read_bytes()

    # (a) HTTP 200 login HTML on /index.php/assignments -> triggers auto-reauth -> bad creds -> auth_expired, cache untouched
    requested_urls = []
    sess = MagicMock()
    sess.headers = {}
    sess.cookies = requests.cookies.RequestsCookieJar()

    def fake_get(url, **kw):
        requested_urls.append(url)
        return FakeHttpResponse(status_code=200, text=LOGIN_HTML_PAGE, url=tongji_oj_client.OJ_ASSIGNMENTS_URL)

    sess.get.side_effect = fake_get
    monkeypatch.setattr(tongji_oj_client.requests, "Session", lambda: sess)
    monkeypatch.setattr(
        tongji_oj_client,
        "local_login",
        lambda u, acc, pwd: {"ok": False, "error_kind": "auth_expired", "code": "oj_invalid_credentials", "error": "密码错误"},
    )
    res_a = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_a["needs_reauth"] is True and res_a["sync_state"] == "auth_expired"
    assert cache_file.read_bytes() == before
    assert platform_sync.get("alice", "tongjioj")["sync_state"] == "auth_expired"
    # Strictly read-only: only top-level assignments URL requested
    assert requested_urls == [tongji_oj_client.OJ_ASSIGNMENTS_URL]

    # (b) Direct login HTML bypassing auth check -> schema_anomaly (http_200_html_login), cache untouched
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", lambda u: (LOGIN_HTML_PAGE, None))
    res_b = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_b["sync_state"] == "schema_anomaly" and res_b["code"] == "http_200_html_login"
    assert cache_file.read_bytes() == before
    assert platform_sync.get("alice", "tongjioj")["anomaly_code"] == "http_200_html_login"


def test_tongjioj_f2_empty_page_complete_empty_vs_unrecognized_html(alice, monkeypatch):
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", cookies={"shjsession": "s"})
    cache_file = alice / "tongjioj_cache.json"

    # (a) Valid empty page (pseudo-course 1 + course with "Nothing to display") -> complete_empty
    empty_course_html = _oj_page(_oj_course_html("45", "数据结构", "<tr><td colspan='8'>Nothing to display</td></tr>"))
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", lambda u: (empty_course_html, None))
    res_empty = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_empty["ok"] is True and res_empty["sync_state"] == "complete_empty" and res_empty["items"] == []
    st_empty = platform_sync.get("alice", "tongjioj")
    assert st_empty["sync_state"] == "complete_empty"
    assert st_empty["directory_confirmed"] is True
    assert st_empty["expected_scope_count"] == 1
    assert st_empty["confirmed_scopes"] == [{"id": "45", "name": "数据结构"}]
    prior_complete = st_empty["last_complete_sync_at"]

    # (b) Unrecognized HTML maintenance page -> schema_anomaly, directory_confirmed=False, cache untouched
    before = cache_file.read_bytes()
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", lambda u: ("<html><body>Maintenance</body></html>", None))
    res_bad = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_bad["sync_state"] == "schema_anomaly" and res_bad["cached"] is True
    assert cache_file.read_bytes() == before
    st_bad = platform_sync.get("alice", "tongjioj")
    assert st_bad["sync_state"] == "schema_anomaly"
    assert st_bad["directory_confirmed"] is False
    assert st_bad["expected_scope_count"] is None
    assert st_bad["last_complete_sync_at"] == prior_complete


def test_tongjioj_f3_single_course_missing_table_partial_success_and_stale_cache(alice, monkeypatch):
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", cookies={"shjsession": "s"})
    old_45 = {"id": "tjoj_100", "title": "课程45旧作业", "course_id": "45", "missing_streak": 3, "last_seen_at": "2026-07-01T00:00:00Z"}
    tongji_oj_client._save_cache_payload("alice", [old_45], [{"id": "45", "name": "数据结构"}])
    platform_sync.record_result("alice", "tongjioj", ok=True, has_cache=True)
    prior_complete = platform_sync.get("alice", "tongjioj")["last_complete_sync_at"]

    partial_html = _oj_page(
        '<h2 id="course_btn" data-id="45"><a>45: 数据结构</a></h2><div id="course45">加载失败</div>',
        _oj_course_html("46", "计算机网络", _oj_row_html("Lab1", "590")),
    )
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", lambda u: (partial_html, None))
    res = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_complete"] is False and res["partial"] is True and res["sync_state"] == "partial_success"

    cached_doc = read_json_file(alice / "tongjioj_cache.json", {})
    assert cached_doc["sync_complete"] is False
    assert tongji_oj_client._is_cache_fresh(cached_doc) is False  # Partial cache NEVER treated as fresh!
    saved = {it["id"]: it for it in cached_doc["items"]}
    assert saved["tjoj_100"] == old_45  # missing_streak NOT incremented
    assert saved["tjoj_590"]["course_id"] == "46"

    st = platform_sync.get("alice", "tongjioj")
    assert st["sync_state"] == "partial_success"
    assert st["last_complete_sync_at"] == prior_complete
    assert st["confirmed_scopes"] == [{"id": "46", "name": "计算机网络"}]
    assert len(st["unconfirmed_scopes"]) == 1 and st["unconfirmed_scopes"][0]["id"] == "45"
    assert st["item_counts"]["preserved_unconfirmed"] == 1
    assert sync_credibility.evaluate_platform("tongjioj", st, has_cache=True)["is_confirmed"] is False


def test_tongjioj_f4_truncated_html_unconfirmed_and_protects_cache(alice, monkeypatch):
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", cookies={"shjsession": "s"})
    old_46 = {"id": "tjoj_460", "title": "被截断课程的旧作业", "course_id": "46"}
    tongji_oj_client._save_cache_payload("alice", [old_46], [{"id": "46", "name": "操作系统"}])
    platform_sync.record_result("alice", "tongjioj", ok=True, has_cache=True)
    prior_complete = platform_sync.get("alice", "tongjioj")["last_complete_sync_at"]

    # (a) Truncated HTML after course 45 table closes (missing </html>, course 46 cut off) -> partial_success, directory_confirmed=False
    trunc_partial = _oj_page(
        _oj_course_html("45", "数据结构", _oj_row_html("HW1", "590")),
        '<h2 id="course_btn" data-id="46"><a>46: 操作系统</a></h2><div id="course46"><table><tr><td>cut',
        closed_html=False,
    )
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", lambda u: (trunc_partial, None))
    res_p = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_p["sync_state"] == "partial_success" and res_p["sync_complete"] is False
    saved = {it["id"]: it for it in read_json_file(alice / "tongjioj_cache.json", {})["items"]}
    assert "tjoj_460" in saved and "tjoj_590" in saved
    st_p = platform_sync.get("alice", "tongjioj")
    assert st_p["sync_state"] == "partial_success"
    assert st_p["directory_confirmed"] is False
    assert st_p["expected_scope_count"] is None
    assert st_p["last_complete_sync_at"] == prior_complete
    assert st_p["unconfirmed_scopes"][0]["error_code"] == "truncated_html_document"

    # (b) Truncated HTML with 0 confirmed tables -> schema_anomaly, cache strictly untouched
    before = (alice / "tongjioj_cache.json").read_bytes()
    trunc_zero = "<!DOCTYPE html><html><body><h2 data-id='45'><a>45: 数据结构</a></h2><div id='course45'><table"
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", lambda u: (trunc_zero, None))
    res_z = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_z["sync_state"] == "schema_anomaly" and res_z["code"] == "truncated_html_document"
    assert (alice / "tongjioj_cache.json").read_bytes() == before


def test_tongjioj_f5_shifted_columns_schema_anomaly_zero_silent_drop(alice, monkeypatch):
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", cookies={"shjsession": "s"})
    tongji_oj_client._save_cache_payload("alice", [{"id": "tjoj_590", "title": "正常作业", "course_id": "45"}], [{"id": "45", "name": "算法"}])
    before = (alice / "tongjioj_cache.json").read_bytes()

    # Shifted columns: extra column inserted before Problems so col[2] has no problems_list href and col[6] is "100%"
    shifted_row = (
        "<tr><td>HW1</td><td>EXTRA_COL</td><td>Default</td>"
        '<td><a href="/index.php/assignments/problems_list/590">5 problems</a></td>'
        "<td>10 submissions</td><td>100%</td><td>NOT_A_DATE</td><td>2099-10-08 23:59:59</td><td>Open</td></tr>"
    )
    shifted_html = _oj_page(_oj_course_html("45", "算法", shifted_row))
    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", lambda u: (shifted_html, None))

    res = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res["sync_state"] == "schema_anomaly" and res["code"] == "schema_shifted_table_columns"
    assert (alice / "tongjioj_cache.json").read_bytes() == before
    st = platform_sync.get("alice", "tongjioj")
    assert st["sync_state"] == "schema_anomaly"
    assert st["anomaly_code"] == "schema_shifted_table_columns"


def test_tongjioj_f6_reauth_5xx_transient_vs_auth_expired_and_revision_invariant(alice, monkeypatch):
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", login_mode="iam", cookies={"shjsession": "expired"})
    rev_initial = tongji_oj_client._connection_revision("alice")
    assert rev_initial == 1
    tongji_oj_client._save_cache_payload("alice", [{"id": "tjoj_1", "title": "保留", "course_id": "45"}], [])
    before = (alice / "tongjioj_cache.json").read_bytes()
    platform_sync.mark_connected("alice", "tongjioj")

    sess = MagicMock()
    sess.headers = {}
    sess.cookies = requests.cookies.RequestsCookieJar()
    sess.get.return_value = FakeHttpResponse(status_code=200, text=LOGIN_HTML_PAGE, url=tongji_oj_client.OJ_LOGIN_URL)
    monkeypatch.setattr(tongji_oj_client.requests, "Session", lambda: sess)

    # (a) IAM returns 5xx / transient -> transient_failure, stays connected, cache untouched
    monkeypatch.setattr(
        tongji_oj_client,
        "iam_login",
        lambda u, sid, pwd: {"ok": False, "error_kind": "transient_failure", "code": "http_503", "error": "统一身份认证服务暂不可用"},
    )
    res_503 = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_503["sync_state"] == "transient_failure" and "needs_reauth" not in res_503
    assert platform_sync.get("alice", "tongjioj")["connection_state"] == "connected"
    assert (alice / "tongjioj_cache.json").read_bytes() == before

    # (b) IAM triggers 2FA / CAPTCHA / bad creds -> auth_expired + needs_reauth, cache untouched
    monkeypatch.setattr(
        tongji_oj_client,
        "iam_login",
        lambda u, sid, pwd: {"ok": False, "need_second_auth": True, "error_kind": "auth_expired", "code": "oj_iam_reauth_required", "error": "需加强认证"},
    )
    res_2fa = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_2fa["sync_state"] == "auth_expired" and res_2fa["needs_reauth"] is True
    assert platform_sync.get("alice", "tongjioj")["connection_state"] == "needs_reauth"
    assert (alice / "tongjioj_cache.json").read_bytes() == before

    # (c) Successful auto-reauth saves refreshed cookies WITHOUT bumping tongjioj_connection_revision or deleting cache!
    platform_sync.mark_connected("alice", "tongjioj")
    valid_html = _oj_page(_oj_course_html("45", "算法", _oj_row_html("HW1", "590")))
    call_idx = {"n": 0}

    def expired_then_ok(url, **kw):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return FakeHttpResponse(status_code=200, text=LOGIN_HTML_PAGE, url=tongji_oj_client.OJ_LOGIN_URL)
        return FakeHttpResponse(status_code=200, text=valid_html, url=tongji_oj_client.OJ_ASSIGNMENTS_URL)

    sess.get.side_effect = expired_then_ok

    def auto_reauth_ok(u, sid, pwd):
        tongji_oj_client.save_credentials(u, sid, pwd, login_mode="iam", cookies={"shjsession": "fresh"})
        return {"ok": True}

    monkeypatch.setattr(tongji_oj_client, "iam_login", auto_reauth_ok)
    res_ok = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_ok["ok"] is True and res_ok["sync_state"] == "complete_success"
    assert tongji_oj_client._connection_revision("alice") == rev_initial  # NOT bumped by auto-reauth!


def test_tongjioj_f7_f8_disconnect_revision_guard_and_out_of_order_attempt_seq(alice, monkeypatch):
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", cookies={"shjsession": "s"})
    rev1 = tongji_oj_client._connection_revision("alice")
    assert rev1 == 1

    # F7: disconnect mid-sync bumps tongjioj_connection_revision and aborts writeback
    def disconnect_mid_fetch(u):
        tongji_oj_client.logout("alice")
        return _oj_page(_oj_course_html("45", "算法", _oj_row_html("幽灵OJ", "901"))), None

    monkeypatch.setattr(tongji_oj_client, "_fetch_authenticated_assignments", disconnect_mid_fetch)
    res_disc = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res_disc["committed"] is False and res_disc["reason"] == "revision_changed"
    assert tongji_oj_client._connection_revision("alice") == rev1 + 1
    assert not (alice / "tongjioj_cache.json").exists()

    # F8: out-of-order concurrent sync completions rejected by attempt_seq
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", cookies={"shjsession": "s"})
    seq_old, ts_old = platform_sync.begin_sync_attempt()
    seq_new, ts_new = platform_sync.begin_sync_attempt()

    monkeypatch.setattr(
        tongji_oj_client,
        "_fetch_authenticated_assignments",
        lambda u: (_oj_page(_oj_course_html("45", "算法", _oj_row_html("新OJ作业", "902"))), None),
    )
    res_new = tongji_oj_client.fetch_assignments("alice", force_fetch=True, attempt_seq=seq_new, attempt_started_at=ts_new)
    assert res_new["ok"] is True
    assert platform_sync.get("alice", "tongjioj")["last_attempt_seq"] == seq_new

    monkeypatch.setattr(
        tongji_oj_client,
        "_fetch_authenticated_assignments",
        lambda u: (_oj_page(_oj_course_html("45", "算法", _oj_row_html("旧OJ作业", "901"))), None),
    )
    res_old = tongji_oj_client.fetch_assignments("alice", force_fetch=True, attempt_seq=seq_old, attempt_started_at=ts_old)
    assert res_old["committed"] is False and res_old["reason"] == "stale_attempt"
    assert [it["id"] for it in read_json_file(alice / "tongjioj_cache.json", {})["items"]] == ["tjoj_902"]
    assert platform_sync.get("alice", "tongjioj")["last_attempt_seq"] == seq_new


def test_tongjioj_f9_f10_readonly_manual_completion_and_temporary_drop_retention(alice, monkeypatch):
    """OJ is strictly read-only GET /index.php/assignments (remote_status='unknown'; F9 upstream
    submitted N/A -> verify manual completion preserved & dropped pending items retained for 30d with
    missing_streak + MergeReport item_counts).
    """
    tongji_oj_client.save_credentials("alice", "2559999", "pwd", cookies={"shjsession": "valid"})
    due_soon = (now_shanghai() + timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
    page1 = _oj_page(_oj_course_html(
        "45", "算法",
        _oj_row_html("HW1", "701", finish=due_soon) + _oj_row_html("HW2", "702", finish=due_soon),
    ))
    page2 = _oj_page(_oj_course_html("45", "算法", _oj_row_html("HW2", "702", finish=due_soon)))

    requested = []
    current_html = {"body": page1}

    class ReadOnlySession:
        def __init__(self):
            self.headers = {}
            self.cookies = requests.cookies.RequestsCookieJar()

        def get(self, url, **kw):
            requested.append(("GET", url))
            assert url == tongji_oj_client.OJ_ASSIGNMENTS_URL
            return FakeHttpResponse(status_code=200, text=current_html["body"], url=url)

        def post(self, url, **kw):
            raise AssertionError(f"Read-only OJ sync must never POST: {url}")

    monkeypatch.setattr(tongji_oj_client.requests, "Session", ReadOnlySession)

    res1 = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    assert res1["ok"] is True and all(it["remote_status"] == "unknown" for it in res1["items"])
    assert platform_sync.get("alice", "tongjioj")["item_counts"] == {"total": 2, "added": 2, "retained": 0, "preserved_unconfirmed": 0}

    # Manual completion on HW2 preserved across next sync; pending HW1 dropped temporarily -> retained!
    tongji_oj_client.update_state("alice", "complete", "tjoj_702")
    current_html["body"] = page2
    res2 = tongji_oj_client.fetch_assignments("alice", force_fetch=True)
    by_id = {it["id"]: it for it in res2["items"]}
    assert set(by_id) == {"tjoj_701", "tjoj_702"}
    assert by_id["tjoj_701"]["retained_after_upstream_drop"] is True and by_id["tjoj_701"]["missing_streak"] == 1
    assert platform_sync.get("alice", "tongjioj")["item_counts"] == {"total": 2, "added": 0, "retained": 1, "preserved_unconfirmed": 0}

    projected = {p.raw["id"]: p for p in project_platform_items(res2["items"], tongji_oj_client.load_state("alice"))}
    assert projected["tjoj_702"].state.status == "completed"
    assert projected["tjoj_701"].state.status == "pending"
    assert requested == [("GET", tongji_oj_client.OJ_ASSIGNMENTS_URL)] * 2
