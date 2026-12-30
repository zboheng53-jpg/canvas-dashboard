"""Unit tests for Stage R3 Core Foundation:
- sync_credibility.py (6 explicit sync states, first-failure unconfirmed invariant,
  scope/directory completeness, staleness thresholds, concise Chinese UI copy,
  legacy R1/pre-R3 backward compat, HTTP-200 login HTML & renamed-field checks,
  single-read evaluate_user & calendar_eligibility_report)
- platforms/base.py (MergeReport counts with return_report=True and legacy compat)
- credential_vault.py (SchemaAnomalyError & structured IncompleteSyncError)
"""
from __future__ import annotations

from datetime import datetime, timedelta
import pytest

import credential_vault
import platform_sync
import sync_credibility
from platforms.base import MergeReport, merge_platform_items_with_retention
from storage import read_json_file, write_json_file
from time_semantics import SHANGHAI_TZ
import user_paths

FIXED_NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=SHANGHAI_TZ)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# ---------------------------------------------------------------------------
# 1. Six explicit sync states & first-failure immediate unconfirmed rule
# ---------------------------------------------------------------------------

def test_all_six_explicit_sync_states():
    recent = _iso(FIXED_NOW - timedelta(minutes=10))

    # 1) complete_success
    s1 = sync_credibility.evaluate_platform(
        "haoke",
        {
            "connection_state": "connected",
            "data_state": "fresh",
            "sync_state": "complete_success",
            "last_complete_sync_at": recent,
            "last_attempt_at": recent,
            "directory_confirmed": True,
            "expected_scope_count": 3,
            "confirmed_scopes": [{"id": "1", "name": "高数"}, {"id": "2", "name": "线代"}, {"id": "3", "name": "大物"}],
            "unconfirmed_scopes": [],
            "item_counts": {"total": 5, "added": 1, "retained": 0, "preserved_unconfirmed": 0},
            "calendar_eligible": True,
        },
        now=FIXED_NOW,
    )
    assert s1["sync_state"] == "complete_success"
    assert s1["credibility"] == "confirmed"
    assert s1["freshness"] == "fresh"
    assert s1["is_confirmed"] is True
    assert s1["is_degraded"] is False
    assert s1["ui_badge"] == "已连接"
    assert s1["ui_summary"] == ""
    assert s1["confirmed_scope_count"] == 3
    assert s1["expected_scope_count"] == 3

    # 2) complete_empty
    s2 = sync_credibility.evaluate_platform(
        "canvas",
        {
            "connection_state": "connected",
            "data_state": "fresh",
            "sync_state": "complete_empty",
            "last_complete_sync_at": recent,
            "last_attempt_at": recent,
            "directory_confirmed": True,
            "expected_scope_count": 1,
            "confirmed_scopes": [{"id": "feed", "name": "Canvas 日历馈送"}],
            "item_counts": {"total": 0, "added": 0, "retained": 0, "preserved_unconfirmed": 0},
        },
        now=FIXED_NOW,
    )
    assert s2["sync_state"] == "complete_empty"
    assert s2["credibility"] == "confirmed_empty"
    assert s2["freshness"] == "fresh"
    assert s2["is_confirmed"] is True
    assert s2["is_degraded"] is False
    assert s2["scope_kind"] == "feed"

    # 3) partial_success (VERY FIRST failure, 1 second after fresh sync!)
    s3 = sync_credibility.evaluate_platform(
        "haoke",
        {
            "connection_state": "connected",
            "data_state": "partial",
            "sync_state": "partial_success",
            "last_complete_sync_at": _iso(FIXED_NOW - timedelta(seconds=10)),
            "last_attempt_at": _iso(FIXED_NOW - timedelta(seconds=1)),
            "consecutive_failures": 1,
            "error_code": "sync_incomplete",
            "directory_confirmed": True,
            "expected_scope_count": 4,
            "confirmed_scopes": [{"id": "1", "name": "高数"}, {"id": "2", "name": "线代"}, {"id": "3", "name": "英语"}],
            "unconfirmed_scopes": [{"id": "4", "name": "大学物理", "reason": "接口超时", "error_code": "timeout"}],
        },
        now=FIXED_NOW,
    )
    assert s3["sync_state"] == "partial_success"
    assert s3["credibility"] == "partial"
    assert s3["freshness"] == "partial"
    assert s3["freshness"] != "fresh"
    assert s3["is_confirmed"] is False
    assert s3["is_degraded"] is True
    assert s3["ui_badge"] == "部分未确认"
    assert s3["ui_summary"] == "好课有 1 门课程尚未确认"
    assert "大学物理" in s3["ui_detail"]

    # 4) transient_failure (1st failure immediately marks unconfirmed!)
    s4 = sync_credibility.evaluate_platform(
        "ketangpai",
        {
            "connection_state": "connected",
            "data_state": "cached",
            "sync_state": "transient_failure",
            "last_complete_sync_at": _iso(FIXED_NOW - timedelta(hours=3, minutes=5)),
            "last_attempt_at": _iso(FIXED_NOW - timedelta(minutes=1)),
            "consecutive_failures": 1,
            "error_code": "upstream_timeout",
            "error_message": "请求超时",
        },
        now=FIXED_NOW,
    )
    assert s4["sync_state"] == "transient_failure"
    assert s4["credibility"] == "transient_error"
    assert s4["freshness"] != "fresh"
    assert s4["is_confirmed"] is False
    assert s4["is_degraded"] is True
    assert s4["ui_summary"] == "课堂派显示的是 3 小时前的数据"

    # 5) auth_expired
    s5 = sync_credibility.evaluate_platform(
        "zhihuishu",
        {
            "connection_state": "needs_reauth",
            "data_state": "cached",
            "sync_state": "auth_expired",
            "last_complete_sync_at": _iso(FIXED_NOW - timedelta(hours=2)),
            "consecutive_failures": 1,
            "error_code": "needs_reauth",
        },
        now=FIXED_NOW,
    )
    assert s5["sync_state"] == "auth_expired"
    assert s5["connection_state"] == "needs_reauth"
    assert s5["credibility"] == "auth_expired"
    assert s5["reauth_required"] is True
    assert s5["is_confirmed"] is False
    assert s5["is_degraded"] is True
    assert s5["ui_badge"] == "需重新登录"
    assert s5["ui_summary"] == "智慧树需要重新登录"

    # 6) schema_anomaly
    s6 = sync_credibility.evaluate_platform(
        "tongjioj",
        {
            "connection_state": "connected",
            "data_state": "cached",
            "sync_state": "schema_anomaly",
            "last_complete_sync_at": _iso(FIXED_NOW - timedelta(minutes=20)),
            "consecutive_failures": 1,
            "anomaly_code": "http_200_html_login",
            "anomaly_message": "平台返回登录页面而非作业列表",
        },
        now=FIXED_NOW,
    )
    assert s6["sync_state"] == "schema_anomaly"
    assert s6["credibility"] == "schema_anomaly"
    assert s6["freshness"] != "fresh"
    assert s6["is_confirmed"] is False
    assert s6["is_degraded"] is True
    assert s6["ui_badge"] == "数据异常"
    assert s6["ui_summary"] == "同济OJ数据格式异常，已保留上次数据"
    assert "登录页面" in s6["ui_detail"]


@pytest.mark.parametrize("extra", [
    {"expected_scope_count": 2, "confirmed_scopes": ["A"]},
    {"expected_scope_count": 2, "confirmed_scopes": [{"id": "A", "name": "X"}, {"id": "A", "name": "Y"}]},
    {"unconfirmed_scopes": ["B"]},
])
def test_inconsistent_success_never_publishes_or_clears_cache(isolated_data, extra):
    path = user_paths.user_dir("alice") / "haoke_cache.json"
    write_json_file(path, [{"id": 1}])
    first = platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    bad = {**first, "sync_state": "complete_empty", "directory_confirmed": True, **extra}
    assert not sync_credibility.evaluate_all({"haoke": bad})["all_confirmed"]
    assert not platform_sync.is_complete_result({"ok": True, **bad})
    assert not platform_sync.is_complete_result({"committed": True, "status": bad})
    result = platform_sync.commit_sync_writeback(
        "alice", "haoke", attempt_seq=2, attempt_started_at=None,
        outcome=sync_credibility.SyncOutcome("haoke", "complete_empty", has_cache=True,
                                             directory_confirmed=True, **extra),
        write_cache_fn=lambda: write_json_file(path, []),
    )
    assert not result["ok"] and not result["cache_written"]
    assert result["status"]["last_complete_sync_at"] == first["last_complete_sync_at"]
    assert read_json_file(path, []) == [{"id": 1}]


@pytest.mark.parametrize("flags", [{"ok": False}, {"ok": True, "partial": True}, {"ok": True, "cached": True}])
def test_legacy_success_requires_consistent_flags(isolated_data, flags):
    first = platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    status = platform_sync.record_result("alice", "haoke", sync_state="complete_empty", has_cache=True, **flags)
    assert status["last_complete_sync_at"] == first["last_complete_sync_at"]
    assert status["sync_state"] not in sync_credibility.COMPLETE_SYNC_STATES


def test_same_attempt_cannot_overwrite_an_already_published_result(isolated_data):
    path = user_paths.user_dir("alice") / "haoke_cache.json"
    def publish(rows):
        return platform_sync.commit_sync_writeback(
            "alice", "haoke", attempt_seq=42, attempt_started_at=None,
            outcome=sync_credibility.SyncOutcome("haoke", "complete_success", has_cache=True),
            write_cache_fn=lambda: write_json_file(path, rows),
        )
    first = publish([{"id": 1}])
    retry = publish([{"id": 2}])
    assert not retry["cache_written"]
    assert platform_sync.get("alice", "haoke") == first["status"]
    assert read_json_file(path, []) == [{"id": 1}]


def test_directory_fetch_failure_never_misclassified_as_zero_courses():
    # Even if a buggy caller passes expected_scope_count=0 or sync_state="complete_empty"
    # alongside directory_confirmed=False, evaluator must fail closed!
    ev = sync_credibility.evaluate_platform(
        "haoke",
        {
            "connection_state": "connected",
            "data_state": "cached",
            "sync_state": "complete_empty",
            "directory_confirmed": False,
            "expected_scope_count": 0,
            "last_complete_sync_at": _iso(FIXED_NOW - timedelta(minutes=15)),
            "consecutive_failures": 1,
        },
        now=FIXED_NOW,
    )
    assert ev["directory_confirmed"] is False
    assert ev["expected_scope_count"] is None
    assert ev["sync_state"] == "transient_failure"
    assert ev["is_confirmed"] is False
    assert ev["is_degraded"] is True
    assert "课程目录" in ev["ui_summary"]

    # SyncOutcome constructor also rejects contradictory complete_empty + directory_confirmed=False
    with pytest.raises(ValueError, match="directory_confirmed"):
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="complete_empty",
            directory_confirmed=False,
        )


def test_staleness_thresholds_match_http_and_zhihuishu_policy():
    # Zhihuishu 16h ago -> aging, STILL confirmed (preserves test_agent_v2.py:140-141!)
    zhs_16h = sync_credibility.evaluate_platform(
        "zhihuishu",
        {
            "connection_state": "connected",
            "data_state": "fresh",
            "last_success_at": _iso(FIXED_NOW - timedelta(hours=16)),
        },
        now=FIXED_NOW,
    )
    assert zhs_16h["freshness"] == "aging"
    assert zhs_16h["is_stale"] is False
    assert zhs_16h["is_confirmed"] is True
    assert zhs_16h["is_degraded"] is False

    # Zhihuishu 25h ago -> stale, unconfirmed
    zhs_25h = sync_credibility.evaluate_platform(
        "zhihuishu",
        {
            "connection_state": "connected",
            "data_state": "fresh",
            "last_success_at": _iso(FIXED_NOW - timedelta(hours=25)),
        },
        now=FIXED_NOW,
    )
    assert zhs_25h["freshness"] == "stale"
    assert zhs_25h["is_stale"] is True
    assert zhs_25h["is_confirmed"] is False
    assert zhs_25h["is_degraded"] is True
    assert zhs_25h["ui_summary"] == "智慧树显示的是 1 天前的数据"

    # Ketangpai 3h ago with complete_success -> aging (2 < 3 <= 6), confirmed
    ktp_3h = sync_credibility.evaluate_platform(
        "ketangpai",
        {
            "connection_state": "connected",
            "data_state": "fresh",
            "last_success_at": _iso(FIXED_NOW - timedelta(hours=3)),
        },
        now=FIXED_NOW,
    )
    assert ktp_3h["freshness"] == "aging"
    assert ktp_3h["is_confirmed"] is True

    # Ketangpai 7h ago -> stale (> 6h), unconfirmed
    ktp_7h = sync_credibility.evaluate_platform(
        "ketangpai",
        {
            "connection_state": "connected",
            "data_state": "fresh",
            "last_success_at": _iso(FIXED_NOW - timedelta(hours=7)),
        },
        now=FIXED_NOW,
    )
    assert ktp_7h["freshness"] == "stale"
    assert ktp_7h["is_stale"] is True
    assert ktp_7h["is_confirmed"] is False
    assert ktp_7h["ui_summary"] == "课堂派显示的是 7 小时前的数据"


def test_legacy_r1_and_pre_r3_status_backward_compatibility():
    recent = _iso(FIXED_NOW - timedelta(minutes=5))
    # R1 status shape: data_state="partial", failed_courses=["高等数学"], no sync_state field
    r1_partial = sync_credibility.evaluate_platform(
        "haoke",
        {
            "connection_state": "connected",
            "data_state": "partial",
            "last_success_at": recent,
            "last_attempt_at": recent,
            "consecutive_failures": 1,
            "error_code": "sync_incomplete",
            "error_message": "部分课程同步失败",
            "failed_courses": ["高等数学", "大学物理"],
        },
        now=FIXED_NOW,
    )
    assert r1_partial["sync_state"] == "partial_success"
    assert r1_partial["is_confirmed"] is False
    assert r1_partial["is_degraded"] is True
    assert r1_partial["unconfirmed_scope_count"] == 2
    assert [s["name"] for s in r1_partial["unconfirmed_scopes"]] == ["高等数学", "大学物理"]
    assert r1_partial["ui_summary"] == "好课有 2 门课程尚未确认"

    # Pre-R1 status shape: only connection_state + last_success_at + error_code="partial_fetch"
    legacy_zhs = sync_credibility.evaluate_platform(
        "zhihuishu",
        {
            "connection_state": "connected",
            "data_state": "cached",
            "last_success_at": recent,
            "consecutive_failures": 1,
            "error_code": "partial_fetch",
        },
        now=FIXED_NOW,
    )
    assert legacy_zhs["sync_state"] == "partial_success"
    assert legacy_zhs["is_confirmed"] is False
    assert legacy_zhs["ui_summary"] == "智慧树部分内容尚未确认"


# ---------------------------------------------------------------------------
# 2. Account-level evaluate_all, empty_todo_copy, priority sorting, single-read
# ---------------------------------------------------------------------------

def test_evaluate_all_empty_todo_copy_and_issue_priority():
    recent = _iso(FIXED_NOW - timedelta(minutes=10))

    # Case 1: No platforms configured -> 全部清零
    all_unconfigured = sync_credibility.evaluate_all({}, now=FIXED_NOW)
    assert all_unconfigured["all_confirmed"] is True
    assert all_unconfigured["has_unconfirmed"] is False
    assert all_unconfigured["empty_todo_copy"] == "全部清零"
    assert all_unconfigured["primary_issue"] is None

    # Case 2: Configured & all confirmed (including confirmed_empty) -> 全部清零
    all_ok = sync_credibility.evaluate_all(
        {
            "canvas": {"connection_state": "connected", "sync_state": "complete_empty", "last_complete_sync_at": recent},
            "haoke": {"connection_state": "connected", "sync_state": "complete_success", "last_complete_sync_at": recent},
        },
        now=FIXED_NOW,
    )
    assert all_ok["all_confirmed"] is True
    assert all_ok["empty_todo_copy"] == "全部清零"
    assert all_ok["degraded_sources"] == []

    # Case 3: Mixed anomalies -> NEVER 全部清零, priority: auth_expired > schema_anomaly > partial > stale
    mixed = sync_credibility.evaluate_all(
        {
            "canvas": {"connection_state": "connected", "sync_state": "complete_success", "last_complete_sync_at": recent},
            "ketangpai": {"connection_state": "connected", "sync_state": "complete_success", "last_complete_sync_at": _iso(FIXED_NOW - timedelta(hours=8))},
            "haoke": {
                "connection_state": "connected",
                "sync_state": "partial_success",
                "last_complete_sync_at": recent,
                "unconfirmed_scopes": [{"id": "c1", "name": "电路"}],
            },
            "tongjioj": {"connection_state": "connected", "sync_state": "schema_anomaly", "last_complete_sync_at": recent},
            "zhihuishu": {"connection_state": "needs_reauth", "sync_state": "auth_expired", "last_complete_sync_at": recent},
        },
        now=FIXED_NOW,
    )
    assert mixed["all_confirmed"] is False
    assert mixed["has_unconfirmed"] is True
    assert mixed["empty_todo_copy"] == "暂无已确认待办，部分来源尚未更新"
    assert mixed["empty_todo_copy"] != "全部清零"
    assert [i["platform"] for i in mixed["issues"]] == ["zhihuishu", "tongjioj", "haoke", "ketangpai"]
    assert mixed["primary_issue"]["message"] == "智慧树需要重新登录"
    assert mixed["reauth_platforms"] == ["zhihuishu"]
    assert mixed["confirmed_sources"] == ["canvas"]
    assert set(mixed["unconfirmed_sources"]) == {"haoke", "zhihuishu", "ketangpai", "tongjioj"}


def test_evaluate_user_reads_status_file_once_and_calendar_eligibility(isolated_data, monkeypatch):
    import auth

    auth.register("alice", "password123")
    write_json_file(user_paths.user_dir("alice") / "canvas_cache.json", [])
    write_json_file(user_paths.user_dir("alice") / "haoke_cache.json", [])
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=True)
    platform_sync.record_result(
        "alice",
        "haoke",
        ok=True,
        has_cache=True,
    )
    platform_sync.record_result(
        "alice",
        "haoke",
        ok=False,
        has_cache=True,
        partial=True,
        error_code="sync_incomplete",
        failed_courses=["高等数学"],
    )
    platform_sync.mark_disconnected("alice", "ketangpai", has_cache=True)

    reads = {"count": 0}
    real_read = platform_sync.read_json_file

    def counting_read(path, default):
        if str(path).endswith("platform_sync_status.json"):
            reads["count"] += 1
        return real_read(path, default)

    monkeypatch.setattr(platform_sync, "read_json_file", counting_read)

    res = sync_credibility.evaluate_user("alice")
    assert reads["count"] == 1
    assert res["platforms"]["canvas"]["is_confirmed"] is True
    assert res["platforms"]["haoke"]["sync_state"] == "partial_success"
    assert res["platforms"]["haoke"]["is_confirmed"] is False
    assert res["platforms"]["haoke"]["ui_summary"] == "好课有 1 门课程尚未确认"
    assert res["empty_todo_copy"] == "暂无已确认待办，部分来源尚未更新"

    # Calendar eligibility preserves legacy_default ONLY for unrecorded platforms
    cal = sync_credibility.calendar_eligibility_report("alice", legacy_default=True)
    assert "canvas" in cal["eligible_sources"]
    assert "haoke" in cal["eligible_sources"]
    assert "haoke" in cal["unconfirmed_eligible_sources"]
    assert "ketangpai" not in cal["eligible_sources"]
    assert "ketangpai" in cal["ineligible_sources"]
    # Unrecorded platform (zhixuemeng) inherits legacy_default=True
    assert "zhixuemeng" in cal["eligible_sources"]

    cal_strict = sync_credibility.calendar_eligibility_report("alice", legacy_default=False)
    assert "zhixuemeng" not in cal_strict["eligible_sources"]


# ---------------------------------------------------------------------------
# 3. Shared HTTP-200 login HTML & renamed-field anomaly classifiers
# ---------------------------------------------------------------------------

def test_classify_http_200_anomaly_json_ical_and_html():
    # JSON expected
    assert sync_credibility.classify_http_200_anomaly('{"code": 200, "data": []}', expected_kind="json") is None
    login_html = '<!DOCTYPE html><html><head><title>统一身份认证</title></head><body><form action="/cas/login"><input type="password"></form></body></html>'
    a_json_login = sync_credibility.classify_http_200_anomaly(login_html, expected_kind="json")
    assert a_json_login is not None
    assert a_json_login.anomaly_code == "http_200_html_login"
    assert a_json_login.is_login_html is True

    generic_html = "<!DOCTYPE html><html><body><h1>502 Maintenance</h1></body></html>"
    a_json_html = sync_credibility.classify_http_200_anomaly(generic_html, expected_kind="json")
    assert a_json_html is not None
    assert a_json_html.anomaly_code == "http_200_unexpected_html"
    assert a_json_html.is_login_html is False

    assert sync_credibility.classify_http_200_anomaly("", expected_kind="json").anomaly_code == "empty_json_body"
    assert sync_credibility.classify_http_200_anomaly("not json at all", expected_kind="json").anomaly_code == "invalid_json_payload"

    # iCal expected
    valid_ical = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    assert sync_credibility.classify_http_200_anomaly(valid_ical, expected_kind="ical") is None
    assert sync_credibility.classify_http_200_anomaly(login_html, expected_kind="ical").anomaly_code == "http_200_html_login"
    assert sync_credibility.classify_http_200_anomaly("BEGIN:VCALENDAR\nBEGIN:VEVENT\n", expected_kind="ical").anomaly_code == "truncated_ical_feed"
    assert sync_credibility.classify_http_200_anomaly("plain text", expected_kind="ical").anomaly_code == "invalid_ical_envelope"

    # HTML expected (Tongji OJ): must NOT false-positive on logout link or assignment text!
    valid_oj_html = (
        '<!DOCTYPE html><html><head><title>Assignments - Tongji Online Judge</title></head>'
        '<body><a href="https://oj.tongji.edu.cn/index.php/login/logout">Logout</a>'
        '<h2 data-id="45"><a>45: 数据结构</a></h2>'
        '<div id="course45"><table><tr><td>实验1: 统一身份认证协议分析</td></tr></table></div>'
        '</body></html>'
    )
    assert sync_credibility.classify_http_200_anomaly(valid_oj_html, expected_kind="html") is None
    assert sync_credibility.classify_http_200_anomaly(login_html, expected_kind="html").anomaly_code == "http_200_html_login"
    truncated_html = "<!DOCTYPE html><html><body><h2 data-id='45'><a>45: 课程</a></h2>"
    assert sync_credibility.classify_http_200_anomaly(truncated_html, expected_kind="html").anomaly_code == "truncated_html_document"

    # Regression probes: valid JSON & iCal containing HTML fragments / login prose MUST NOT false-positive!
    benign_json_with_html = (
        '{"code": 200, "data": {"rowList": [{"taskId": 1, '
        '"content": "<div>请先完成统一身份认证并下载资料</div>"}]}}'
    )
    assert sync_credibility.classify_http_200_anomaly(benign_json_with_html, expected_kind="json") is None

    benign_ical_with_html = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "SUMMARY:作业1\r\nDESCRIPTION:<div>请登录课程网站下载附件</div>\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    assert sync_credibility.classify_http_200_anomaly(benign_ical_with_html, expected_kind="ical") is None

    # Minimal non-form login HTML stub on JSON endpoint still classified as http_200_html_login
    stub_login_html = "<html><body>会话已过期，请重新登录</body></html>"
    assert sync_credibility.classify_http_200_anomaly(stub_login_html, expected_kind="json").anomaly_code == "http_200_html_login"

    # SSO redirect / OJ Unified_Certification link on HTML endpoint IS detected as login HTML
    sso_redirect_html = (
        "<html><head><script>window.location.href='https://iam.tongji.edu.cn/idp/authcenter/ActionAuthChain';</script></head><body></body></html>"
    )
    assert sync_credibility.classify_http_200_anomaly(sso_redirect_html, expected_kind="html").anomaly_code == "http_200_html_login"
    oj_sso_html = '<html><body><a href="/index.php/login/Unified_Certification">统一身份认证登录</a></body></html>'
    assert sync_credibility.classify_http_200_anomaly(oj_sso_html, expected_kind="html").anomaly_code == "http_200_html_login"


def test_validate_non_empty_records_schema_detects_renamed_fields():
    # Empty list is legitimate -> None
    assert sync_credibility.validate_non_empty_records_schema([], (("taskId",), ("taskName", "title"))) is None

    # Matching records -> None
    good_rows = [{"taskId": 101, "taskName": "作业1"}]
    assert sync_credibility.validate_non_empty_records_schema(good_rows, (("taskId",), ("taskName", "title"))) is None

    # Renamed primary ID key -> anomaly (prevents silent empty wipe!)
    renamed_rows = [{"workUuid": "abc", "taskName": "作业1"}]
    anomaly = sync_credibility.validate_non_empty_records_schema(renamed_rows, (("taskId",), ("taskName", "title")))
    assert anomaly is not None
    assert anomaly.anomaly_code == "schema_missing_required_fields"

    # Non-dict elements -> anomaly
    bad_type = ["not-a-dict"]
    assert sync_credibility.validate_non_empty_records_schema(bad_type, (("id",),)).anomaly_code == "schema_invalid_record_type"


# ---------------------------------------------------------------------------
# 4. platforms/base.py MergeReport & backward compatibility
# ---------------------------------------------------------------------------

def test_merge_platform_items_with_report_counts_and_compat():
    now = datetime(2026, 9, 10, 12, 0, 0, tzinfo=SHANGHAI_TZ)
    existing = [
        {"id": "keep_updated", "course_id": "c1", "due_ts": "2026-09-12T23:59:00+08:00", "remote_status": "pending"},
        {"id": "unconfirmed_course_item", "course_id": "c2", "due_ts": "2026-09-12T23:59:00+08:00", "missing_streak": 2, "last_seen_at": "2026-09-01T00:00:00Z"},
        {"id": "dropped_unfinished", "course_id": "c1", "due_ts": "2026-09-05T23:59:00+08:00", "remote_status": "pending"},
        {"id": "dropped_reopened", "course_id": "c1", "due_ts": "2026-09-05T23:59:00+08:00", "remote_status": "submitted"},
        {"id": "dropped_submitted", "course_id": "c1", "due_ts": "2026-09-05T23:59:00+08:00", "remote_status": "submitted"},
        {"id": "dropped_expired", "course_id": "c1", "due_ts": "2026-07-01T23:59:00+08:00", "remote_status": "pending"},
    ]
    incoming = [
        {"id": "keep_updated", "course_id": "c1", "due_ts": "2026-09-12T23:59:00+08:00", "remote_status": "pending"},
        {"id": "brand_new", "course_id": "c1", "due_ts": "2026-09-15T23:59:00+08:00", "remote_status": "pending"},
    ]
    local_states = {
        "dropped_reopened": {"local_completion": "reopened", "ignored": False, "deleted": False},
    }

    # Backward-compatible default returns plain list
    plain = merge_platform_items_with_retention(
        existing,
        incoming,
        local_states,
        now,
        preserve_unseen=lambda item: item.get("course_id") == "c2",
    )
    assert isinstance(plain, list)

    # return_report=True returns (list, MergeReport) with exact counts
    merged, report = merge_platform_items_with_retention(
        existing,
        incoming,
        local_states,
        now,
        preserve_unseen=lambda item: item.get("course_id") == "c2",
        return_report=True,
    )
    assert isinstance(report, MergeReport)
    assert report.added == 1          # brand_new
    assert report.updated == 1        # keep_updated
    assert report.preserved_unconfirmed == 1  # unconfirmed_course_item
    assert report.retained == 2       # dropped_unfinished + dropped_reopened
    assert report.pruned == 2         # dropped_submitted + dropped_expired
    assert report.total == len(merged) == 5
    assert report.to_dict() == {
        "total": 5,
        "added": 1,
        "updated": 1,
        "retained": 2,
        "preserved_unconfirmed": 1,
        "pruned": 2,
    }

    by_id = {item["id"]: item for item in merged}
    # Unconfirmed course item keeps its original missing_streak & last_seen_at untouched
    assert by_id["unconfirmed_course_item"]["missing_streak"] == 2
    assert by_id["unconfirmed_course_item"]["last_seen_at"] == "2026-09-01T00:00:00Z"
    # Reopened item retained even though upstream marked submitted
    assert by_id["dropped_reopened"]["retained_after_upstream_drop"] is True
    assert by_id["dropped_reopened"]["missing_streak"] == 1


# ---------------------------------------------------------------------------
# 5. credential_vault.py SchemaAnomalyError & structured IncompleteSyncError
# ---------------------------------------------------------------------------

def test_schema_anomaly_and_structured_incomplete_sync_errors():
    err = credential_vault.SchemaAnomalyError(
        "返回登录页",
        code="http_200_html_login",
        detail="<!DOCTYPE html>",
    )
    assert isinstance(err, credential_vault.CredentialVaultError)
    assert err.code == "http_200_html_login"
    assert err.anomaly_code == "http_200_html_login"
    assert err.detail == "<!DOCTYPE html>"

    # Legacy IncompleteSyncError constructor stays 100% compatible
    legacy_inc = credential_vault.IncompleteSyncError("部分失败", code="zxm_incomplete", failed_courses=["c1"])
    assert legacy_inc.failed_courses == ["c1"]
    assert legacy_inc.confirmed_scopes == []
    assert legacy_inc.unconfirmed_scopes == []
    assert legacy_inc.partial_items == []
    assert legacy_inc.directory_confirmed is None

    # Structured IncompleteSyncError derives failed_courses when omitted
    rich_inc = credential_vault.IncompleteSyncError(
        "部分课程失败",
        confirmed_scopes=[{"id": "1", "name": "高数"}],
        unconfirmed_scopes=[{"id": "2", "name": "大学物理", "reason": "超时", "error_code": "timeout"}],
        partial_items=[{"id": "h1"}],
        directory_confirmed=True,
        expected_scope_count=2,
    )
    assert rich_inc.failed_courses == ["大学物理"]
    assert rich_inc.confirmed_scopes == [{"id": "1", "name": "高数"}]
    assert rich_inc.unconfirmed_scopes[0]["reason"] == "超时"
    assert rich_inc.partial_items == [{"id": "h1"}]
    assert rich_inc.directory_confirmed is True
    assert rich_inc.expected_scope_count == 2


def test_sync_outcome_disconnected_never_synced_and_refreshing_invariants():
    recent = _iso(FIXED_NOW - timedelta(minutes=5))

    # SyncOutcome.to_record_kwargs() carries all R3 + R1-compatible keys
    outcome = sync_credibility.SyncOutcome(
        platform="haoke",
        sync_state="partial_success",
        has_cache=True,
        directory_confirmed=True,
        expected_scope_count=2,
        confirmed_scopes=[sync_credibility.SyncScope(id="1", name="高数").to_dict()],
        unconfirmed_scopes=[
            sync_credibility.SyncScope(
                id="2",
                name="大学物理",
                status="unconfirmed",
                reason="超时",
                error_code="timeout",
            ).to_dict()
        ],
        item_counts={"total": 4, "added": 1, "retained": 1, "preserved_unconfirmed": 2},
        error_code="sync_incomplete",
        error_message="好课有 1 门课程尚未确认",
    )
    assert outcome.is_complete is False
    kwargs = outcome.to_record_kwargs()
    assert kwargs["ok"] is False
    assert kwargs["partial"] is True
    assert kwargs["sync_state"] == "partial_success"
    assert kwargs["failed_courses"] == ["大学物理"]
    assert kwargs["expected_scope_count"] == 2
    assert kwargs["item_counts"]["preserved_unconfirmed"] == 2

    # Newly connected platform that has never completed a sync is NOT confirmed
    never_synced = sync_credibility.evaluate_platform(
        "canvas",
        {"connection_state": "connected", "data_state": "unavailable"},
        now=FIXED_NOW,
    )
    assert never_synced["is_confirmed"] is False
    assert never_synced["is_degraded"] is True
    assert never_synced["credibility"] == "unconfirmed"
    assert never_synced["ui_badge"] == "待同步"

    # Refreshing while previously partial still stays unconfirmed (never hides anomaly)
    retrying = sync_credibility.evaluate_platform(
        "haoke",
        {
            "connection_state": "connected",
            "data_state": "partial",
            "sync_state": "partial_success",
            "last_complete_sync_at": recent,
            "unconfirmed_scopes": [{"id": "2", "name": "大学物理"}],
        },
        now=FIXED_NOW,
        refreshing=True,
    )
    assert retrying["ui_badge"] == "同步中…"
    assert retrying["is_confirmed"] is False
    assert retrying["is_degraded"] is True

    # partial_success with has_cache=False keeps both data_state & freshness as unavailable
    partial_no_cache = sync_credibility.evaluate_platform(
        "haoke",
        {
            "connection_state": "connected",
            "data_state": "unavailable",
            "sync_state": "partial_success",
            "unconfirmed_scopes": [{"id": "2", "name": "大学物理"}],
        },
        now=FIXED_NOW,
        has_cache=False,
    )
    assert partial_no_cache["data_state"] == "unavailable"
    assert partial_no_cache["freshness"] == "unavailable"
    assert partial_no_cache["is_confirmed"] is False

    # Disconnected with 3h-old cache surfaces age and never claims confirmed
    disc = sync_credibility.evaluate_platform(
        "ketangpai",
        {
            "connection_state": "disconnected",
            "data_state": "cached",
            "last_complete_sync_at": _iso(FIXED_NOW - timedelta(hours=3)),
        },
        now=FIXED_NOW,
        has_cache=True,
    )
    assert disc["credibility"] == "disconnected"
    assert disc["is_confirmed"] is False
    assert disc["is_degraded"] is True
    assert disc["ui_badge"] == "已断开"
    assert disc["ui_summary"] == "课堂派已断开，显示的是 3 小时前的数据"

    # evaluate_all respects connection_state_override (e.g. Zhihuishu need_relogin)
    ev = sync_credibility.evaluate_all(
        {"zhihuishu": {"connection_state": "connected", "sync_state": "complete_success", "last_complete_sync_at": recent}},
        now=FIXED_NOW,
        overrides={"zhihuishu": {"connection_state": "needs_reauth", "has_cache": True}},
    )
    assert ev["reauth_platforms"] == ["zhihuishu"]
    assert ev["platforms"]["zhihuishu"]["sync_state"] == "auth_expired"
    assert ev["platforms"]["zhihuishu"]["ui_summary"] == "智慧树需要重新登录"
    assert ev["empty_todo_copy"] == "暂无已确认待办，部分来源尚未更新"


# ---------------------------------------------------------------------------
# 6. R3 Step 1: platform_sync + http_sync 6-state schema & guarded writeback
# ---------------------------------------------------------------------------

def test_platform_sync_extended_schema_defaults_and_bidirectional_timestamp_sync(isolated_data):
    import auth

    auth.register("alice", "password123")
    loaded = platform_sync.load("alice")
    assert loaded["version"] == 1
    assert loaded["platforms"]["canvas"]["scope_kind"] == "feed"
    assert loaded["platforms"]["haoke"]["scope_kind"] == "course"
    assert loaded["platforms"]["haoke"]["last_attempt_seq"] == 0
    assert loaded["platforms"]["haoke"]["item_counts"] == {
        "total": 0, "added": 0, "retained": 0, "preserved_unconfirmed": 0,
    }

    # Record complete sync then mutate ONLY last_success_at (legacy test_agent_v2 pattern)
    platform_sync.record_result("alice", "zhihuishu", ok=True, has_cache=True)
    older = _iso(FIXED_NOW - timedelta(hours=16))
    updated = platform_sync.update("alice", "zhihuishu", lambda v: {**v, "last_success_at": older})
    assert updated["last_success_at"] == older
    assert updated["last_complete_sync_at"] == older

    # Mutate ONLY last_complete_sync_at -> mirrors back to last_success_at
    newer = _iso(FIXED_NOW - timedelta(hours=2))
    updated2 = platform_sync.update("alice", "zhihuishu", lambda v: {**v, "last_complete_sync_at": newer})
    assert updated2["last_success_at"] == newer
    assert updated2["last_complete_sync_at"] == newer

    # Verify disconnect -> reconnect stays unconfirmed until a new complete sync runs
    platform_sync.mark_disconnected("alice", "zhihuishu", has_cache=True)
    assert platform_sync.get("alice", "zhihuishu")["calendar_eligible"] is False
    platform_sync.mark_connected("alice", "zhihuishu")
    reconn = platform_sync.response_sync("alice", "zhihuishu", has_cache=True)
    assert reconn["connection_state"] == "connected"
    assert reconn["calendar_eligible"] is False
    assert reconn["is_confirmed"] is False
    assert reconn["credibility"] == "unconfirmed"


def test_commit_sync_writeback_guards_out_of_order_disconnect_and_cache_protection(isolated_data):
    import agent_ledger
    import auth

    auth.register("alice", "password123")
    identity = auth.session_identity("alice")
    cache_path = user_paths.user_dir("alice") / "haoke_cache.json"

    seq1, started1 = platform_sync.begin_sync_attempt()
    seq2, started2 = platform_sync.begin_sync_attempt()
    assert seq2 > seq1

    # Sync #2 (newer) completes FIRST with complete_success -> writes cache & status
    res2 = platform_sync.commit_sync_writeback(
        "alice",
        "haoke",
        attempt_seq=seq2,
        attempt_started_at=started2,
        outcome=sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="complete_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=2,
            confirmed_scopes=[{"id": "1", "name": "高数"}, {"id": "2", "name": "线代"}],
            item_counts={"total": 1, "added": 1, "retained": 0, "preserved_unconfirmed": 0},
        ),
        write_cache_fn=lambda: write_json_file(cache_path, [{"id": 200, "title": "最新作业", "due_ts": None}]),
        expected_identity=identity,
        revision_check=lambda: True,
    )
    assert res2["committed"] is True
    assert res2["cache_written"] is True
    assert res2["status"]["sync_state"] == "complete_success"
    assert res2["status"]["last_attempt_seq"] == seq2
    assert res2["status"]["calendar_eligible"] is True
    cursor_after_2 = agent_ledger.changes("alice")["cursor"]
    cache_bytes_after_2 = cache_path.read_bytes()

    # Sync #1 (older, started before Sync #2) finishes LATER -> MUST be rejected cleanly!
    stale_cache_called = {"called": False}

    def stale_cache_write():
        stale_cache_called["called"] = True
        write_json_file(cache_path, [{"id": 100, "title": "过期旧数据", "due_ts": None}])

    res1 = platform_sync.commit_sync_writeback(
        "alice",
        "haoke",
        attempt_seq=seq1,
        attempt_started_at=started1,
        outcome=sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="complete_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=1,
            confirmed_scopes=[{"id": "1", "name": "高数"}],
            item_counts={"total": 1, "added": 1, "retained": 0, "preserved_unconfirmed": 0},
        ),
        write_cache_fn=stale_cache_write,
        expected_identity=identity,
        revision_check=lambda: True,
    )
    assert res1["committed"] is False
    assert res1["reason"] == "stale_attempt"
    assert stale_cache_called["called"] is False
    assert cache_path.read_bytes() == cache_bytes_after_2
    assert platform_sync.get("alice", "haoke")["last_attempt_seq"] == seq2
    assert agent_ledger.changes("alice", cursor_after_2)["has_changes"] is False

    # Fault #7: Mid-sync disconnect (revision_check=False) -> rejected without touching cache or status
    seq3, started3 = platform_sync.begin_sync_attempt()
    rev_cache_called = {"called": False}
    res_rev = platform_sync.commit_sync_writeback(
        "alice",
        "haoke",
        attempt_seq=seq3,
        attempt_started_at=started3,
        outcome=sync_credibility.SyncOutcome(platform="haoke", sync_state="complete_empty", has_cache=True),
        write_cache_fn=lambda: rev_cache_called.__setitem__("called", True),
        expected_identity=identity,
        revision_check=lambda: False,
    )
    assert res_rev["committed"] is False
    assert res_rev["reason"] == "revision_changed"
    assert rev_cache_called["called"] is False
    assert cache_path.read_bytes() == cache_bytes_after_2

    # Cache protection: transient_failure / auth_expired / schema_anomaly NEVER call write_cache_fn
    # and NEVER advance last_complete_sync_at or clear calendar_eligible!
    prior_complete = platform_sync.get("alice", "haoke")["last_complete_sync_at"]
    for bad_state, extra in (
        ("transient_failure", {"directory_confirmed": False, "error_code": "upstream_timeout"}),
        ("schema_anomaly", {"anomaly_code": "http_200_html_login", "anomaly_message": "返回登录页"}),
        ("auth_expired", {"error_code": "needs_reauth", "error_message": "令牌过期"}),
    ):
        seq_bad, started_bad = platform_sync.begin_sync_attempt()
        bad_cache_called = {"called": False}
        res_bad = platform_sync.commit_sync_writeback(
            "alice",
            "haoke",
            attempt_seq=seq_bad,
            attempt_started_at=started_bad,
            outcome=sync_credibility.SyncOutcome(
                platform="haoke",
                sync_state=bad_state,
                has_cache=True,
                **extra,
            ),
            write_cache_fn=lambda: bad_cache_called.__setitem__("called", True),
            expected_identity=identity,
            revision_check=lambda: True,
        )
        assert res_bad["committed"] is True
        assert res_bad["cache_written"] is False
        assert bad_cache_called["called"] is False
        assert cache_path.read_bytes() == cache_bytes_after_2
        st = platform_sync.get("alice", "haoke")
        assert st["sync_state"] == bad_state
        assert st["last_complete_sync_at"] == prior_complete
        assert st["last_success_at"] == prior_complete
        assert st["calendar_eligible"] is True
        if bad_state == "transient_failure":
            assert st["directory_confirmed"] is False
            assert st["expected_scope_count"] is None

    # partial_success DOES allow writing updated cache while NOT advancing last_complete_sync_at
    seq_part, started_part = platform_sync.begin_sync_attempt()
    res_part = platform_sync.commit_sync_writeback(
        "alice",
        "haoke",
        attempt_seq=seq_part,
        attempt_started_at=started_part,
        outcome=sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="partial_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=2,
            confirmed_scopes=[{"id": "1", "name": "高数"}],
            unconfirmed_scopes=[{"id": "2", "name": "线代", "reason": "超时", "error_code": "timeout"}],
            item_counts={"total": 2, "added": 1, "retained": 0, "preserved_unconfirmed": 1},
            error_code="sync_incomplete",
        ),
        write_cache_fn=lambda: write_json_file(
            cache_path,
            [{"id": 200, "title": "最新作业", "due_ts": None}, {"id": 201, "title": "新确认作业", "due_ts": None}],
        ),
        expected_identity=identity,
        revision_check=lambda: True,
    )
    assert res_part["committed"] is True
    assert res_part["cache_written"] is True
    assert res_part["status"]["sync_state"] == "partial_success"
    assert res_part["status"]["data_state"] == "partial"
    assert res_part["status"]["last_complete_sync_at"] == prior_complete
    assert res_part["status"]["expected_scope_count"] == 2
    assert len(read_json_file(cache_path, [])) == 2

    # response_sync returns unified evaluated credibility fields + legacy keys
    pub = platform_sync.response_sync("alice", "haoke", has_cache=True)
    assert pub["sync_state"] == "partial_success"
    assert pub["data_state"] == "partial"
    assert pub["freshness"] == "partial"
    assert pub["is_confirmed"] is False
    assert pub["is_degraded"] is True
    assert pub["ui_summary"] == "好课有 1 门课程尚未确认"
    assert pub["failed_courses"] == ["线代"]
    assert pub["item_counts"]["preserved_unconfirmed"] == 1


def test_record_sync_outcome_wal_crash_recovery_and_http_sync_attempt_context(isolated_data, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import agent_ledger
    import auth
    import http_sync
    import tx_wal

    auth.register("alice", "password123")
    cache_path = user_paths.user_dir("alice") / "canvas_cache.json"
    write_json_file(cache_path, [])
    seq_a, started_a = platform_sync.begin_sync_attempt()

    # Crash between primary status write and ledger write on record_sync_outcome
    def crash_before_ledger(point, ctx):
        if point == "before_ledger_write":
            raise tx_wal.SimulatedCrashError("crash before ledger")

    with tx_wal.failpoint_hook(crash_before_ledger):
        with pytest.raises(tx_wal.SimulatedCrashError):
            platform_sync.record_sync_outcome(
                "alice",
                "canvas",
                sync_credibility.SyncOutcome(
                    platform="canvas",
                    sync_state="complete_empty",
                    has_cache=True,
                    directory_confirmed=True,
                    expected_scope_count=1,
                    confirmed_scopes=[{"id": "feed", "name": "Canvas 日历馈送"}],
                    item_counts={"total": 0, "added": 0, "retained": 0, "preserved_unconfirmed": 0},
                ),
                attempt_seq=seq_a,
                attempt_started_at=started_a,
            )

    wal_path = tx_wal.wal_path_for("alice")
    assert wal_path.exists()
    wal_bytes = wal_path.read_bytes()

    # Reading recovers WAL cleanly and preserves complete_empty + attempt_seq
    recovered = platform_sync.get("alice", "canvas")
    assert not wal_path.exists()
    assert recovered["sync_state"] == "complete_empty"
    assert recovered["last_attempt_seq"] == seq_a
    assert recovered["calendar_eligible"] is True

    # Replay 5x -> idempotent, never reverts newer attempt
    seq_b, started_b = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        "alice",
        "canvas",
        sync_credibility.SyncOutcome(
            platform="canvas",
            sync_state="schema_anomaly",
            has_cache=True,
            anomaly_code="invalid_ical_envelope",
            anomaly_message="非 iCal 内容",
        ),
        attempt_seq=seq_b,
        attempt_started_at=started_b,
    )
    for _ in range(5):
        wal_path.write_bytes(wal_bytes)
        assert tx_wal.recover_pending_tx("alice") is True
    assert platform_sync.get("alice", "canvas")["sync_state"] == "schema_anomaly"
    assert platform_sync.get("alice", "canvas")["last_attempt_seq"] == seq_b

    # Verify http_sync exposes current_sync_attempt() and classifies commit_sync_writeback outcomes
    observed = {}
    identity = auth.session_identity("alice")
    haoke_cache = user_paths.user_dir("alice") / "haoke_cache.json"
    with http_sync._lock:
        http_sync._platforms.pop("haoke", None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(http_sync, "_executor", pool)

        def run_commit(outcome, *, override_seq=None):
            def job_fn():
                seq_now, started_now = http_sync.current_sync_attempt()
                observed["last_attempt"] = (seq_now, started_now)
                return platform_sync.commit_sync_writeback(
                    "alice",
                    "haoke",
                    attempt_seq=override_seq if override_seq is not None else seq_now,
                    attempt_started_at=started_now,
                    outcome=outcome,
                    write_cache_fn=lambda: write_json_file(haoke_cache, []),
                    expected_identity=identity,
                    revision_check=lambda: True,
                )

            assert http_sync.submit_http_sync("alice", "haoke", job_fn) is True
            pool.submit(lambda: None).result(timeout=5)

        # 1) complete_success -> stats["success"] += 1
        run_commit(sync_credibility.SyncOutcome(platform="haoke", sync_state="complete_success", has_cache=True))
        # 2) complete_empty -> stats["success"] += 1
        run_commit(sync_credibility.SyncOutcome(platform="haoke", sync_state="complete_empty", has_cache=True))
        latest_seq = observed["last_attempt"][0]
        # 3) partial_success -> stats["failed"] += 1
        run_commit(
            sync_credibility.SyncOutcome(
                platform="haoke",
                sync_state="partial_success",
                has_cache=True,
                unconfirmed_scopes=[{"id": "2", "name": "大学物理"}],
            )
        )
        # 4) schema_anomaly -> stats["failed"] += 1
        run_commit(
            sync_credibility.SyncOutcome(
                platform="haoke",
                sync_state="schema_anomaly",
                has_cache=True,
                anomaly_code="http_200_html_login",
            )
        )
        # 5) stale_attempt -> stats["cancelled"] += 1
        run_commit(
            sync_credibility.SyncOutcome(platform="haoke", sync_state="complete_success", has_cache=True),
            override_seq=latest_seq - 1,
        )

    assert observed["last_attempt"] is not None
    assert isinstance(observed["last_attempt"][0], int) and observed["last_attempt"][0] > 0
    assert isinstance(observed["last_attempt"][1], str)
    assert http_sync.current_sync_attempt() is None
    stats = http_sync._platforms["haoke"]
    assert stats["success"] == 2
    assert stats["failed"] == 2
    assert stats["cancelled"] == 1
    assert stats["last_success_at"] is not None

    # Bare commit dict without top-level ok/sync_state is also classified accurately
    assert platform_sync.is_complete_result({"committed": True, "status": {"sync_state": "complete_success"}}) is True
    assert platform_sync.is_complete_result({"committed": True, "status": {"sync_state": "complete_empty"}}) is True
    assert platform_sync.is_complete_result({"committed": True, "status": {"sync_state": "partial_success"}}) is False
    assert platform_sync.is_complete_result({"committed": False, "status": {"sync_state": "complete_success"}}) is False


def test_mark_connected_resets_degraded_connected_platform_and_wal_recovers(isolated_data):
    import auth
    import tx_wal

    auth.register("alice", "password123")
    platform_sync.mark_connected("alice", "haoke")
    platform_sync.record_sync_outcome(
        "alice",
        "haoke",
        sync_credibility.SyncOutcome(platform="haoke", sync_state="complete_success", has_cache=True),
    )

    # Put already-connected haoke into schema_anomaly, partial_success, and transient_failure
    # and verify mark_connected cleanly clears sync_state, bumps connected_at, and survives WAL crash.
    for degraded_outcome in (
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="schema_anomaly",
            has_cache=True,
            anomaly_code="http_200_html_login",
            anomaly_message="返回登录页",
        ),
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="partial_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=2,
            unconfirmed_scopes=[{"id": "2", "name": "大学物理"}],
        ),
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="transient_failure",
            has_cache=True,
            directory_confirmed=False,
            error_code="timeout",
            error_message="连接超时",
        ),
    ):
        before = platform_sync.record_sync_outcome("alice", "haoke", degraded_outcome)
        assert before["connection_state"] == "connected"
        assert before["sync_state"] == degraded_outcome.sync_state
        before_stamp = platform_sync._status_stamp(before)

        def crash_after_wal(point, ctx):
            if point == "after_wal_write":
                raise tx_wal.SimulatedCrashError("crash after wal")

        with tx_wal.failpoint_hook(crash_after_wal):
            with pytest.raises(tx_wal.SimulatedCrashError):
                platform_sync.mark_connected("alice", "haoke")

        # Recovery must NOT false-positive on identical stamp; it must apply the reset!
        after = platform_sync.get("alice", "haoke")
        assert not tx_wal.wal_path_for("alice").exists()
        assert after["connection_state"] == "connected"
        assert after["sync_state"] is None
        assert after["consecutive_failures"] == 0
        assert after["error_code"] is None
        assert after["anomaly_code"] is None
        assert after["unconfirmed_scopes"] == []
        assert after["failed_courses"] == []
        assert after["data_state"] != "partial"
        assert platform_sync._status_stamp(after) > before_stamp

        ev = platform_sync.response_sync("alice", "haoke", has_cache=True)
        assert ev["sync_state"] is None
        assert ev["credibility"] == "unconfirmed"
        assert ev["ui_badge"] == "待同步"
        assert ev["is_confirmed"] is False
