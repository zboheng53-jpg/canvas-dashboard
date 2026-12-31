"""Stage R4 Backend Consumers: Unified Sync Credibility & Cross-Consumer Parity Tests.

Verifies single-source-of-truth credibility consistency across:
1. Web `/api/bootstrap` (`view=overview` and `full`), all 6 `/api/<platform>/config`
   GET endpoints, and `/api/<platform>/todos?cache_only=1`.
2. Agent v2 `get_overview`, `list_changes`, MCP `canvas://health`, and MCP `tools/call`
   text summaries (including 0-todo unconfirmed -> `暂无已确认待办，部分来源尚未更新`
   vs all-confirmed -> `全部清零`).
3. `agent_ledger._health()` 1st-attempt `schema_anomaly` / `partial_success` /
   `auth_expired` / `transient_failure` emitting `platform_offline` immediately and
   `platform_recovered` upon complete sync recovery.
4. Calendar `.ics` (`X-WR-CALDESC`, VEVENT `DESCRIPTION` `_sync_warning`, unchanged
   `UID`/`SUMMARY`/`DTSTART`/`DTEND`/`VALARM`) and `GET /api/apple-calendar/subscription`.
5. `/api/bootstrap` reads `platform_sync_status.json` once.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import time

from icalendar import Calendar
import pytest

import agent_ledger
import app as dashboard_app
import apple_calendar
import dashboard_preferences
import haoke_client
import ketangpai_client
import platform_sync
import routes.bootstrap as bootstrap_routes
import sync_credibility
import tongji_oj_client
import user_paths
import zhihuishu_store
import zhixuemeng_client
from storage import read_json_file, write_json_file
from test_action_workspace import workspace
from test_agent_v2 import bearer, issue, tool
from time_semantics import SHANGHAI_TZ


def _seed_mixed_six_platform_credibility(username: str) -> None:
    """Seed 6 distinct credibility states via platform_sync.record_sync_outcome (no client mocks)."""
    u_dir = user_paths.user_dir(username)
    now_cst = datetime.now(SHANGHAI_TZ)

    # 1. Canvas: complete_success (fresh, confirmed)
    dashboard_app.save_feed_url(username, "https://canvas.tongji.edu.cn/feeds/calendars/user_test.ics")
    write_json_file(u_dir / "canvas_cache.json", [
        {"id": "canvas:assignment:1", "title": "Canvas 作业", "course": "高等数学", "due_ts": (now_cst + timedelta(days=3)).isoformat()},
    ])
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        username,
        "canvas",
        sync_credibility.SyncOutcome(
            platform="canvas",
            sync_state="complete_success",
            has_cache=True,
            scope_kind="feed",
            directory_confirmed=True,
            expected_scope_count=1,
            confirmed_scopes=[sync_credibility.SyncScope("feed", "Canvas 日历馈送").to_dict()],
            item_counts={"total": 1, "added": 1, "retained": 0, "preserved_unconfirmed": 0},
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )

    # 2. Haoke: complete once (eligible), then partial_success with 1 unconfirmed course
    haoke_client.save_credentials(username, "stu1", "pass1")
    write_json_file(u_dir / "haoke_cache.json", {
        "items": [
            {"id": 101, "title": "好课已确认作业", "course": "数据结构", "course_id": "c1", "due_ts": (now_cst + timedelta(days=2)).isoformat()},
            {"id": 102, "title": "好课未确认作业", "course": "操作系统", "course_id": "c2", "due_ts": (now_cst + timedelta(days=4)).isoformat()},
        ]
    })
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        username,
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="complete_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=2,
            confirmed_scopes=[
                sync_credibility.SyncScope("c1", "数据结构").to_dict(),
                sync_credibility.SyncScope("c2", "操作系统").to_dict(),
            ],
            item_counts={"total": 2, "added": 2, "retained": 0, "preserved_unconfirmed": 0},
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        username,
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="partial_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=2,
            confirmed_scopes=[sync_credibility.SyncScope("c1", "数据结构").to_dict()],
            unconfirmed_scopes=[
                sync_credibility.SyncScope(
                    "c2", "操作系统", status="unconfirmed", reason="分页超时", error_code="timeout"
                ).to_dict()
            ],
            item_counts={"total": 2, "added": 0, "retained": 0, "preserved_unconfirmed": 1},
            error_code="sync_incomplete",
            error_message="1 门课程分页超时",
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )

    # 3. Zhixuemeng: schema_anomaly (HTTP 200 login HTML) with retained cache
    zhixuemeng_client._save_token(username, "tok-zxm")
    platform_sync.mark_connected(username, "zhixuemeng")
    write_json_file(u_dir / "zhixuemeng_cache.json", {
        "ts": now_cst.timestamp(),
        "items": [{"id": "zxm_1", "title": "智学盟缓存作业", "course": "离散数学", "due_ts": (now_cst + timedelta(days=5)).isoformat()}],
        "courses": [{"courseCode": "DM01", "courseName": "离散数学"}],
    })
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        username,
        "zhixuemeng",
        sync_credibility.SyncOutcome(
            platform="zhixuemeng",
            sync_state="schema_anomaly",
            has_cache=True,
            directory_confirmed=False,
            anomaly_code="http_200_html_login",
            anomaly_message="平台返回了登录页 HTML，已保留上次数据",
            error_code="http_200_html_login",
            error_message="平台返回了登录页 HTML，已保留上次数据",
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )

    # 4. Ketangpai: stale (last_complete_sync_at 8 hours ago > 6h stale threshold)
    ketangpai_client._save_token(username, "tok-ktp")
    platform_sync.mark_connected(username, "ketangpai")
    eight_hours_ago = (now_cst - timedelta(hours=8, minutes=5)).isoformat()
    write_json_file(u_dir / "ketangpai_cache.json", {
        "ts": (now_cst - timedelta(hours=8, minutes=5)).timestamp(),
        "items": [{"id": "ktp_hw_1", "title": "课堂派旧作业", "course": "编译原理", "due_ts": (now_cst + timedelta(days=3)).isoformat()}],
        "courses": [{"id": "k1", "coursename": "编译原理"}],
    })
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        username,
        "ketangpai",
        sync_credibility.SyncOutcome(
            platform="ketangpai",
            sync_state="complete_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=1,
            confirmed_scopes=[sync_credibility.SyncScope("k1", "编译原理").to_dict()],
            item_counts={"total": 1, "added": 1, "retained": 0, "preserved_unconfirmed": 0},
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )
    platform_sync.update(
        username,
        "ketangpai",
        lambda v: {**v, "last_complete_sync_at": eight_hours_ago, "last_success_at": eight_hours_ago},
    )

    # 5. Zhihuishu: auth_expired (needs_reauth=True, never completed sync -> ineligible for calendar)
    zhihuishu_store.save_status(username, {"session": "need_relogin", "last_error": "登录已失效"})
    zhihuishu_store.save_cache(username, [
        {"id": "zhs_1", "title": "智慧树缓存作业", "course": "人工智能", "due_ts": (now_cst + timedelta(days=6)).isoformat()}
    ])
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        username,
        "zhihuishu",
        sync_credibility.SyncOutcome(
            platform="zhihuishu",
            sync_state="auth_expired",
            has_cache=True,
            error_code="zhs_needs_reauth",
            error_message="登录态已过期，请重新扫码",
            needs_reauth=True,
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )

    # 6. Tongji OJ: complete_empty (confirmed empty!)
    tongji_oj_client.save_credentials(username, "oj_u", "oj_p")
    write_json_file(u_dir / "tongjioj_cache.json", {"items": [], "courses": [], "sync_complete": True, "updated_at": now_cst.isoformat()})
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        username,
        "tongjioj",
        sync_credibility.SyncOutcome(
            platform="tongjioj",
            sync_state="complete_empty",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=0,
            confirmed_scopes=[],
            item_counts={"total": 0, "added": 0, "retained": 0, "preserved_unconfirmed": 0},
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )


# =====================================================================
# 1. Strict Cross-Consumer Parity (Web, Config, Todos, Agent, MCP, Cal)
# =====================================================================


def test_cross_consumer_parity_all_six_states_and_config_endpoints(workspace, monkeypatch):
    """All consumers (bootstrap overview/full, 6 /config, /todos, Agent get_overview/list_changes,
    MCP canvas://health, Calendar subscription) agree strictly on credibility for all 6 platforms."""
    client, headers = workspace
    monkeypatch.setattr(dashboard_app, "_weather_cache", {
        "siping": {"data": {"ok": True, "temperature": 22, "campus": "siping"}, "cached_at": time.time()}
    })
    # Prevent /api/<p>/config or /todos from spawning live background network jobs
    monkeypatch.setattr(dashboard_app.platform_http, "start_refresh", lambda *a, **k: False)
    monkeypatch.setattr(dashboard_app, "start_canvas_background_refresh", lambda *a, **k: False)
    monkeypatch.setattr(dashboard_app, "start_haoke_background_refresh", lambda *a, **k: False)
    monkeypatch.setattr(tongji_oj_client, "start_background_refresh", lambda *a, **k: False)
    monkeypatch.setattr(dashboard_app.settings, "APPLE_CALENDAR_ENABLED", True)

    _seed_mixed_six_platform_credibility("alice")
    bootstrap_routes.clear_bootstrap_cache()
    token = issue(client, headers, name="PA-Parity", mode="full_collaborate")["token"]

    # Fetch all consumer payloads
    boot_overview = client.get("/api/bootstrap?campus=siping&view=overview").get_json()
    boot_full = client.get("/api/bootstrap?campus=siping").get_json()
    agent_ov = tool(client, token, "get_overview").get_json()
    agent_ch = tool(client, token, "list_changes").get_json()
    mcp_health_resp = client.post(
        "/mcp",
        headers=bearer(token),
        json={"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "canvas://health"}},
    )
    assert mcp_health_resp.status_code == 200
    mcp_health = json.loads(mcp_health_resp.get_json()["result"]["contents"][0]["text"])
    cal_sub = client.get("/api/apple-calendar/subscription").get_json()

    config_endpoints = {
        "canvas": "/api/config",
        "haoke": "/api/haoke/config",
        "zhixuemeng": "/api/zhixuemeng/config",
        "ketangpai": "/api/ketangpai/config",
        "tongjioj": "/api/tongjioj/config",
        "zhihuishu": "/api/zhihuishu/config",
    }
    config_syncs = {}
    for p, url in config_endpoints.items():
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"
        body = resp.get_json()
        assert isinstance(body.get("sync"), dict), f"{url} missing evaluated sync object"
        config_syncs[p] = body["sync"]

    todos_endpoints = {
        "canvas": "/api/canvas/todos?cache_only=1",
        "haoke": "/api/haoke/todos?cache_only=1",
        "zhixuemeng": "/api/zhixuemeng/todos?cache_only=1",
        "ketangpai": "/api/ketangpai/todos?cache_only=1",
        "tongjioj": "/api/tongjioj/todos?cache_only=1",
        "zhihuishu": "/api/zhihuishu/todos",
    }
    todos_syncs = {p: client.get(url).get_json()["sync"] for p, url in todos_endpoints.items()}

    # Expected ground truth for every platform
    expected_states = {
        "canvas": ("complete_success", "confirmed", True, False, False, "已连接"),
        "haoke": ("partial_success", "partial", False, True, False, "部分未确认"),
        "zhixuemeng": ("schema_anomaly", "schema_anomaly", False, True, False, "数据异常"),
        "ketangpai": ("complete_success", "stale", False, True, False, "数据较旧"),
        "zhihuishu": ("auth_expired", "auth_expired", False, True, True, "需重新登录"),
        "tongjioj": ("complete_empty", "confirmed_empty", True, False, False, "已连接"),
    }

    parity_fields = (
        "sync_state",
        "credibility",
        "is_confirmed",
        "is_degraded",
        "reauth_required",
        "ui_badge",
        "ui_summary",
        "unconfirmed_scope_count",
        "failed_courses",
    )

    for p, (exp_sync_state, exp_cred, exp_conf, exp_deg, exp_reauth, exp_badge) in expected_states.items():
        views = {
            "bootstrap_overview": boot_overview["platforms"][p]["sync"],
            "bootstrap_full": boot_full["platforms"][p]["sync"],
            "config": config_syncs[p],
            "todos": todos_syncs[p],
            "agent_overview": agent_ov["platforms"][p],
            "mcp_health": mcp_health["platforms"][p],
            "calendar_sub": cal_sub["sync_credibility"]["platforms"][p],
        }
        ref_view = views["bootstrap_full"]
        assert ref_view["sync_state"] == exp_sync_state, f"{p} sync_state mismatch"
        assert ref_view["credibility"] == exp_cred, f"{p} credibility mismatch"
        assert ref_view["is_confirmed"] is exp_conf, f"{p} is_confirmed mismatch"
        assert ref_view["is_degraded"] is exp_deg, f"{p} is_degraded mismatch"
        assert ref_view["reauth_required"] is exp_reauth, f"{p} reauth_required mismatch"
        assert ref_view["ui_badge"] == exp_badge, f"{p} ui_badge mismatch"

        for name, view in views.items():
            for field in parity_fields:
                assert view[field] == ref_view[field], (
                    f"Parity mismatch for {p}.{field}: {name}={view[field]!r} != bootstrap={ref_view[field]!r}"
                )

    # Check specific concise UI summaries
    assert boot_overview["platforms"]["haoke"]["sync"]["ui_summary"] == "好课有 1 门课程尚未确认"
    assert boot_overview["platforms"]["zhihuishu"]["sync"]["ui_summary"] == "智慧树需要重新登录"
    assert "8 小时前的数据" in boot_overview["platforms"]["ketangpai"]["sync"]["ui_summary"]
    assert "数据格式异常" in boot_overview["platforms"]["zhixuemeng"]["sync"]["ui_summary"]

    # Top-level sync_credibility summary parity across ALL 6 consumers!
    expected_unconfirmed = ["haoke", "zhixuemeng", "zhihuishu", "ketangpai"]
    for label, cred_obj in (
        ("bootstrap_overview", boot_overview["sync_credibility"]),
        ("bootstrap_full", boot_full["sync_credibility"]),
        ("agent_overview", agent_ov["sync_credibility"]),
        ("agent_list_changes", agent_ch["sync_credibility"]),
        ("mcp_health", mcp_health["sync_credibility"]),
        ("calendar_sub", cal_sub["sync_credibility"]),
    ):
        assert cred_obj["has_unconfirmed"] is True, label
        assert cred_obj["all_confirmed"] is False, label
        assert cred_obj["unconfirmed_sources"] == expected_unconfirmed, label
        assert cred_obj["degraded_sources"] == expected_unconfirmed, label
        assert cred_obj["reauth_platforms"] == ["zhihuishu"], label
        assert cred_obj["empty_todo_copy"] == sync_credibility.COPY_UNCONFIRMED_EMPTY, label
        assert cred_obj["primary_issue"]["platform"] == "zhihuishu", label  # highest severity priority!

    # Agent overview/list_changes/health also expose top-level degraded_sources & unconfirmed_sources
    for payload in (agent_ov, agent_ch, mcp_health):
        assert payload["degraded_sources"] == expected_unconfirmed
        assert payload["unconfirmed_sources"] == expected_unconfirmed
    assert boot_overview["reauth_platforms"] == ["zhihuishu"]
    assert boot_full["reauth_platforms"] == ["zhihuishu"]


# =====================================================================
# 2. Agent / MCP Summary Copy: Never `全部清零` When Unconfirmed
# =====================================================================


def test_missing_cache_is_not_a_confirmed_empty_list(workspace, monkeypatch):
    client, headers = workspace
    token = issue(client, headers, name="Missing", mode="read")["token"]
    monkeypatch.setattr(dashboard_app.settings, "APPLE_CALENDAR_ENABLED", True)
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    for status in (
        client.get("/api/bootstrap?view=overview").get_json()["platforms"]["haoke"]["sync"],
        tool(client, token, "get_overview").get_json()["platforms"]["haoke"],
        client.get("/api/apple-calendar/subscription").get_json()["sync_credibility"]["platforms"]["haoke"],
    ):
        assert status["is_confirmed"] is False
        assert status["error_code"] == "cache_missing"
    write_json_file(user_paths.user_dir("alice") / "haoke_cache.json", [])
    assert sync_credibility.evaluate_user("alice")["all_confirmed"]


def test_agent_mcp_summary_zero_todos_never_claims_all_clear_when_unconfirmed(workspace):
    """MCP get_overview & list_changes emit `暂无已确认待办，部分来源尚未更新` when 0 pending
    and any source is unconfirmed, and emit `全部清零` only when all sources are confirmed."""
    client, headers = workspace
    token = issue(client, headers, name="PA-MCP", mode="full_collaborate")["token"]

    # Seed 0 pending tasks, with haoke in partial_success (1 unconfirmed course) & zhihuishu in auth_expired
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        "alice",
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="partial_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=4,
            confirmed_scopes=[
                sync_credibility.SyncScope("c1", "高数").to_dict(),
                sync_credibility.SyncScope("c2", "线代").to_dict(),
                sync_credibility.SyncScope("c3", "概率论").to_dict(),
            ],
            unconfirmed_scopes=[
                sync_credibility.SyncScope("c4", "操作系统", status="unconfirmed", reason="超时").to_dict()
            ],
            error_code="sync_incomplete",
            error_message="操作系统同步超时",
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        "alice",
        "zhihuishu",
        sync_credibility.SyncOutcome(
            platform="zhihuishu",
            sync_state="auth_expired",
            has_cache=False,
            needs_reauth=True,
            error_code="zhs_needs_reauth",
            error_message="请重新登录智慧树",
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )

    mcp_ov = client.post(
        "/mcp",
        headers=bearer(token),
        json={"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "get_overview", "arguments": {}}},
    ).get_json()["result"]
    ov_text = mcp_ov["content"][0]["text"]
    ov_struct = mcp_ov["structuredContent"]

    assert ov_struct["tasks_summary"]["total_pending"] == 0
    assert ov_struct["sync_credibility"]["has_unconfirmed"] is True
    assert ov_struct["sync_credibility"]["empty_todo_copy"] == sync_credibility.COPY_UNCONFIRMED_EMPTY
    assert sync_credibility.COPY_UNCONFIRMED_EMPTY in ov_text
    assert "好课有 1 门课程尚未确认" in ov_text
    assert "智慧树需要重新登录" in ov_text
    assert f"✅ {sync_credibility.COPY_ALL_CLEAR}" not in ov_text
    assert "暂无已确认待办，部分来源尚未更新" in ov_struct["instructions"]

    # list_changes (with current cursor -> no new changes) summarizes concise issues in text
    mcp_ch = client.post(
        "/mcp",
        headers=bearer(token),
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "list_changes", "arguments": {"cursor": ov_struct["cursor"], "compact": True}},
        },
    ).get_json()["result"]
    ch_text = mcp_ch["content"][0]["text"]
    assert not mcp_ch["structuredContent"]["has_changes"]
    assert "compact" not in mcp_ch["structuredContent"]
    assert mcp_ch["structuredContent"]["sync_credibility"]["has_unconfirmed"]
    assert "保持静默" not in ch_text
    assert "好课有 1 门课程尚未确认" in ch_text
    assert "智慧树需要重新登录" in ch_text

    # Now both sources recover to complete_empty -> all_confirmed=True -> emits `全部清零`!
    write_json_file(user_paths.user_dir("alice") / "haoke_cache.json", [])
    zhihuishu_store.save_cache("alice", [])
    for p in ("haoke", "zhihuishu"):
        seq, started = platform_sync.begin_sync_attempt()
        platform_sync.record_sync_outcome(
            "alice",
            p,
            sync_credibility.SyncOutcome(
                platform=p,
                sync_state="complete_empty",
                has_cache=True,
                directory_confirmed=True,
                expected_scope_count=0,
            ),
            attempt_seq=seq,
            attempt_started_at=started,
        )

    mcp_ov_clear = client.post(
        "/mcp",
        headers=bearer(token),
        json={"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "get_overview", "arguments": {}}},
    ).get_json()["result"]
    clear_text = mcp_ov_clear["content"][0]["text"]
    clear_struct = mcp_ov_clear["structuredContent"]
    assert clear_struct["sync_credibility"]["all_confirmed"] is True
    assert clear_struct["sync_credibility"]["empty_todo_copy"] == sync_credibility.COPY_ALL_CLEAR
    assert f"✅ {sync_credibility.COPY_ALL_CLEAR}" in clear_text
    assert sync_credibility.COPY_UNCONFIRMED_EMPTY not in clear_text


# =====================================================================
# 3. agent_ledger._health() 1st-Attempt Failure -> platform_offline
# =====================================================================


@pytest.mark.parametrize(
    "failure_state,expected_health_state,extra_kwargs",
    [
        ("schema_anomaly", "stale", {"anomaly_code": "http_200_html_login", "anomaly_message": "登录页 HTML"}),
        (
            "partial_success",
            "partial",
            {
                "directory_confirmed": True,
                "expected_scope_count": 2,
                "unconfirmed_scopes": [{"id": "c2", "name": "操作系统", "reason": "超时"}],
                "error_code": "sync_incomplete",
            },
        ),
        ("auth_expired", "needs_reauth", {"needs_reauth": True, "error_code": "haoke_auth_expired"}),
        ("transient_failure", "stale", {"error_code": "timeout", "error_message": "请求超时"}),
    ],
)
def test_agent_ledger_first_attempt_failure_emits_platform_offline_and_recovers(
    workspace, failure_state, expected_health_state, extra_kwargs
):
    """1st-attempt schema_anomaly/partial_success/auth_expired/transient_failure immediately
    transitions agent_ledger._health() and emits platform_offline, then platform_recovered on heal."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Health", mode="full_collaborate")["token"]
    u_dir = user_paths.user_dir("alice")
    write_json_file(u_dir / "haoke_cache.json", {"items": []})

    # Baseline complete_empty sync -> connected
    seq, started = platform_sync.begin_sync_attempt()
    st_ok = platform_sync.record_sync_outcome(
        "alice",
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke", sync_state="complete_empty", has_cache=True, directory_confirmed=True, expected_scope_count=0
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )
    assert agent_ledger._health(st_ok) == "connected"
    cursor1 = tool(client, token, "get_overview").get_json()["cursor"]

    # VERY FIRST failure (consecutive_failures == 1) -> must emit platform_offline!
    seq, started = platform_sync.begin_sync_attempt()
    st_fail = platform_sync.record_sync_outcome(
        "alice",
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state=failure_state,
            has_cache=True,
            **extra_kwargs,
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )
    assert st_fail["consecutive_failures"] == 1
    assert agent_ledger._health(st_fail) == expected_health_state

    delta1 = tool(client, token, "list_changes", {"cursor": cursor1}).get_json()
    assert any(
        ev["type"] == "platform_offline" and ev["source"] == "haoke" and ev.get("state") == expected_health_state
        for ev in delta1["events"]
    )
    assert "haoke" in delta1["degraded_sources"]

    # Recover with complete_empty -> emits platform_recovered and clears degraded_sources!
    cursor2 = delta1["cursor"]
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        "alice",
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke", sync_state="complete_empty", has_cache=True, directory_confirmed=True, expected_scope_count=0
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )
    delta2 = tool(client, token, "list_changes", {"cursor": cursor2}).get_json()
    assert any(ev["type"] == "platform_recovered" and ev["source"] == "haoke" for ev in delta2["events"])
    assert "haoke" not in delta2["degraded_sources"]


# =====================================================================
# 4. Calendar .ics Credibility Header, VEVENT Warnings & UID/VALARM Invariance
# =====================================================================


def test_calendar_ics_credibility_header_vevent_warnings_and_uid_valarm_invariance(workspace, monkeypatch):
    """Calendar `.ics` adds X-WR-CALDESC and VEVENT DESCRIPTION `_sync_warning` WITHOUT changing
    UID, SUMMARY, DTSTART, DTEND, or VALARM, and subscription API exposes sync_credibility."""
    client, headers = workspace
    monkeypatch.setattr(dashboard_app.settings, "APPLE_CALENDAR_ENABLED", True)
    u_dir = user_paths.user_dir("alice")
    due1 = "2099-07-12T10:00:00+08:00"
    due2 = "2099-07-13T18:30:00+08:00"
    due3 = "2099-07-14T23:59:00+08:00"

    # Seed haoke cache with 3 pending items (1 confirmed, 1 later-unconfirmed course, 1 retained after upstream drop)
    write_json_file(u_dir / "haoke_cache.json", {
        "items": [
            {"id": 101, "title": "数据结构实验", "course": "数据结构", "course_id": "c1", "due_ts": due1},
            {"id": 102, "title": "操作系统实验", "course": "操作系统", "course_id": "c2", "due_ts": due2},
            {
                "id": 103,
                "title": "保留中的作业",
                "course": "数据结构",
                "course_id": "c1",
                "due_ts": due3,
                "retained_after_upstream_drop": True,
                "missing_streak": 1,
            },
        ]
    })
    # Initial complete sync -> haoke becomes calendar_eligible=True and confirmed
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        "alice",
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="complete_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=2,
            confirmed_scopes=[
                sync_credibility.SyncScope("c1", "数据结构").to_dict(),
                sync_credibility.SyncScope("c2", "操作系统").to_dict(),
            ],
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )

    sub = client.post("/api/apple-calendar/subscription", headers=headers).get_json()
    token_str = sub["token"]

    def _parse_vevents(ics_bytes: bytes):
        cal = Calendar.from_ical(ics_bytes)
        cal_desc = str(cal.get("X-WR-CALDESC") or "")
        events = {}
        for comp in cal.walk("VEVENT"):
            uid = str(comp["UID"])
            alarms = [
                (str(a.get("ACTION")), str(a.get("TRIGGER").to_ical()), str(a.get("DESCRIPTION")))
                for a in comp.subcomponents
                if a.name == "VALARM"
            ]
            events[uid] = {
                "summary": str(comp.get("SUMMARY")),
                "dtstart": comp.get("DTSTART").to_ical(),
                "dtend": comp.get("DTEND").to_ical(),
                "description": str(comp.get("DESCRIPTION") or ""),
                "alarms": alarms,
            }
        return cal_desc, events

    # Baseline (all confirmed)
    baseline_resp = client.get(f"/calendar/{token_str}.ics")
    assert baseline_resp.status_code == 200
    base_desc, base_events = _parse_vevents(baseline_resp.data)
    assert "所有已连接平台均已完整同步" in base_desc
    assert "同步提醒：" not in base_events["haoke-101@canvas-dashboard"]["description"]
    assert "同步提醒：" not in base_events["haoke-102@canvas-dashboard"]["description"]
    assert "该作业上次同步未在远端出现" in base_events["haoke-103@canvas-dashboard"]["description"]

    # Now degrade haoke to partial_success (c2/操作系统 unconfirmed) + zhihuishu auth_expired (never completed -> ineligible)
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        "alice",
        "haoke",
        sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="partial_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=2,
            confirmed_scopes=[sync_credibility.SyncScope("c1", "数据结构").to_dict()],
            unconfirmed_scopes=[sync_credibility.SyncScope("c2", "操作系统", status="unconfirmed", reason="网络超时").to_dict()],
            error_code="sync_incomplete",
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )
    seq, started = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome(
        "alice",
        "zhihuishu",
        sync_credibility.SyncOutcome(
            platform="zhihuishu",
            sync_state="auth_expired",
            has_cache=False,
            needs_reauth=True,
            error_code="zhs_needs_reauth",
        ),
        attempt_seq=seq,
        attempt_started_at=started,
    )

    deg_all_resp = client.get(f"/calendar/{token_str}.ics")
    deg_assign_resp = client.get(f"/calendar/{token_str}/assignments.ics")
    deg_courses_resp = client.get(f"/calendar/{token_str}/courses.ics")
    assert deg_all_resp.status_code == 200
    assert deg_assign_resp.status_code == 200
    assert deg_courses_resp.status_code == 200

    deg_desc, deg_events = _parse_vevents(deg_all_resp.data)
    assign_desc, _ = _parse_vevents(deg_assign_resp.data)
    courses_desc, _ = _parse_vevents(deg_courses_resp.data)

    for hdr in (deg_desc, assign_desc):
        assert "好课有 1 门课程尚未确认" in hdr
        assert "智慧树需要重新登录" in hdr
    assert courses_desc == ""  # courses feed does not carry assignment credibility warnings

    # Check VEVENT descriptions carry accurate sync warnings
    assert "好课有 1 门课程尚未确认" in deg_events["haoke-101@canvas-dashboard"]["description"]
    assert "所属课程本次同步尚未确认" in deg_events["haoke-102@canvas-dashboard"]["description"]
    assert "该作业上次同步未在远端出现" in deg_events["haoke-103@canvas-dashboard"]["description"]
    assert "好课有 1 门课程尚未确认" in deg_events["haoke-103@canvas-dashboard"]["description"]

    # CRITICAL INVARIANCE: UID, SUMMARY, DTSTART, DTEND, VALARM unchanged across all 3 events!
    assert set(deg_events.keys()) == set(base_events.keys())
    for uid in ("haoke-101@canvas-dashboard", "haoke-102@canvas-dashboard", "haoke-103@canvas-dashboard"):
        for invariant_key in ("summary", "dtstart", "dtend", "alarms"):
            assert deg_events[uid][invariant_key] == base_events[uid][invariant_key], (
                f"Calendar invariant broken for {uid}.{invariant_key}"
            )

    # GET /api/apple-calendar/subscription returns sync_credibility + eligibility lists
    sub_get = client.get("/api/apple-calendar/subscription").get_json()
    assert sub_get["ok"] is True and sub_get["active"] is True
    sc = sub_get["sync_credibility"]
    assert sc["has_unconfirmed"] is True
    assert "haoke" in sc["eligible_sources"]
    assert "haoke" in sc["unconfirmed_eligible_sources"]
    assert "zhihuishu" in sc["ineligible_sources"]


# =====================================================================
# 5. Bootstrap Single-Read Budget (platform_sync_status.json <= 2)
# =====================================================================


def test_bootstrap_credibility_read_count_budget(workspace, monkeypatch):
    """Both bootstrap views share one status snapshot across all sources."""
    client, headers = workspace
    monkeypatch.setattr(dashboard_app, "_weather_cache", {
        "siping": {"data": {"ok": True, "temperature": 24, "campus": "siping"}, "cached_at": time.time()}
    })
    _seed_mixed_six_platform_credibility("alice")
    bootstrap_routes.clear_bootstrap_cache()

    for query in ("?campus=siping", "?campus=siping&view=overview"):
        bootstrap_routes.clear_bootstrap_cache()
        counts = {"platform_sync": 0}
        orig_read = read_json_file

        def counting_read(path, default=None):
            if getattr(path, "name", "") == "platform_sync_status.json":
                counts["platform_sync"] += 1
            return orig_read(path, default)

        with monkeypatch.context() as mp:
            mp.setattr(platform_sync, "read_json_file", counting_read)
            mp.setattr(bootstrap_routes, "read_json_file", counting_read)
            resp = client.get(f"/api/bootstrap{query}")
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["sync_credibility"]["has_unconfirmed"] is True
            assert counts["platform_sync"] == 1, query
