"""Stage R4 Frontend & Concise UI Credibility E2E Tests (Playwright).

Verifies all 5 user-facing UI credibility scenarios + single-source badge/detail consistency:
1. All confirmed & 0 todos -> Overview shows "全部清零", "#list-updated" is silent/hidden.
2. Partial sync failure (Haoke 1/8 courses failed) -> Overview shows concise
   "好课有 1 门课程尚未确认" and clicking opens Connections -> Haoke showing course coverage
   (7 / 8 门课程已确认), unconfirmed course name & reason, retained count, and last complete sync,
   and opening config never overwrites the badge back to "已连接".
3. Stale data (Ketangpai 3h old after transient failure & 8h old stale) -> Overview shows
   "课堂派显示的是 3 小时前的数据" / "课堂派显示的是 8 小时前的数据".
4. Auth expired (Zhihuishu) -> Overview shows "智慧树需要重新登录"; whereas connected-but-stale
   Zhihuishu shows "数据较旧" and NEVER falsely shows "需重新登录".
5. Unconfirmed source + 0 todos -> Overview KPI & empty state show
   "暂无已确认待办，部分来源尚未更新" (NEVER "全部清零"), and Calendar subscription view
   renders a concise clickable unconfirmed notice linking to Connections & Sync.
"""
from __future__ import annotations

from datetime import timedelta

from playwright.sync_api import expect

import app as dashboard_app
import agent_refresh
import haoke_client
import ketangpai_client
import platform_sync
import sync_credibility
import user_paths
import zhihuishu_store
from storage import write_json_file
from sync_credibility import SyncOutcome, SyncScope
from test_visual_regression import register_dashboard_user

# Capture real store readers at import time (before live_app monkeypatches them).
_REAL_ZHS_LOAD_STATUS = zhihuishu_store.load_status
_REAL_ZHS_LOAD_CACHE = zhihuishu_store.load_cache
_REAL_ZHS_LOAD_STATE = zhihuishu_store.load_state


def _use_real_platform_stores(monkeypatch) -> None:
    """Restore real disk-backed platform credential/cache checks so live_app mocks don't inject Canvas seeded items."""
    monkeypatch.setattr(dashboard_app, "has_feed_url", lambda username: False)
    monkeypatch.setattr(dashboard_app, "has_haoke_credentials", haoke_client.has_credentials)
    monkeypatch.setattr(dashboard_app, "get_haoke_cached_todos", haoke_client.get_cached_todos)
    monkeypatch.setattr(dashboard_app.zhihuishu_store, "load_status", _REAL_ZHS_LOAD_STATUS)
    monkeypatch.setattr(dashboard_app.zhihuishu_store, "load_cache", _REAL_ZHS_LOAD_CACHE)
    monkeypatch.setattr(dashboard_app.zhihuishu_store, "load_state", _REAL_ZHS_LOAD_STATE)


def _setup_user(page, live_app, username: str) -> str:
    return register_dashboard_user(page, live_app, username)


def _reload_settled(page) -> None:
    page.reload()
    page.wait_for_selector(".dashboard-shell")
    page.wait_for_function(
        "() => window.__bootstrapDone === true && Object.values(platformRequests).every(n => n === 0)"
    )


def test_r4_ui_all_confirmed_zero_todos_shows_all_clear_and_quiet_status(live_app, browser, monkeypatch):
    """Scenario 1: All confirmed & 0 todos -> '全部清零' and silent #list-updated."""
    _use_real_platform_stores(monkeypatch)
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        username = _setup_user(page, live_app, "r4clear")
        folder = user_paths.user_dir(username)
        haoke_client.save_credentials(username, "2550001", "secret")
        write_json_file(folder / "haoke_cache.json", [])
        platform_sync.record_sync_outcome(
            username,
            "haoke",
            SyncOutcome(
                platform="haoke",
                sync_state="complete_empty",
                has_cache=True,
                scope_kind="course",
                directory_confirmed=True,
                expected_scope_count=4,
                confirmed_scopes=[
                    SyncScope(id=f"c{i}", name=f"课程{i}").to_dict() for i in range(1, 5)
                ],
                item_counts={"total": 0, "added": 0, "retained": 0, "preserved_unconfirmed": 0},
            ),
        )

        _reload_settled(page)
        expect(page.locator("#stat-pending-count")).to_have_text("0")
        expect(page.locator("#stat-pending-diff")).to_have_text("全部清零")
        expect(page.locator("#list-updated")).to_be_hidden()
        expect(page.locator("#todo-list")).to_contain_text("没有待办事项")
        expect(page.locator("#todo-list")).not_to_contain_text("部分来源尚未更新")
    finally:
        page.close()


def test_r4_ui_partial_sync_overview_prompt_click_opens_connections_detail_and_preserves_badge(
    live_app, browser, monkeypatch
):
    """Scenario 2 & 5: Haoke 1/8 courses failed -> concise overview prompt, never '全部清零',
    clicking opens Connections -> Haoke showing 7/8 coverage, unconfirmed course + reason,
    retained count, and config load does NOT overwrite badge back to '已连接'.
    """
    _use_real_platform_stores(monkeypatch)
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        username = _setup_user(page, live_app, "r4partial")
        folder = user_paths.user_dir(username)
        haoke_client.save_credentials(username, "2550002", "secret")
        write_json_file(folder / "haoke_cache.json", [])

        # Establish an earlier complete sync, then record 1/8 partial failure
        platform_sync.record_sync_outcome(
            username,
            "haoke",
            SyncOutcome(
                platform="haoke",
                sync_state="complete_empty",
                has_cache=True,
                scope_kind="course",
                directory_confirmed=True,
                expected_scope_count=8,
                confirmed_scopes=[SyncScope(id=f"c{i}", name=f"课程{i}").to_dict() for i in range(1, 9)],
            ),
        )
        platform_sync.record_sync_outcome(
            username,
            "haoke",
            SyncOutcome(
                platform="haoke",
                sync_state="partial_success",
                has_cache=True,
                scope_kind="course",
                directory_confirmed=True,
                expected_scope_count=8,
                confirmed_scopes=[SyncScope(id=f"c{i}", name=f"课程{i}").to_dict() for i in range(1, 8)],
                unconfirmed_scopes=[
                    SyncScope(
                        id="c8",
                        name="自动控制原理",
                        status="unconfirmed",
                        reason="第 2 页接口超时",
                        error_code="upstream_timeout",
                    ).to_dict()
                ],
                item_counts={"total": 2, "added": 0, "retained": 0, "preserved_unconfirmed": 2},
                error_code="sync_incomplete",
                error_message="好课部分课程同步失败（自动控制原理）",
            ),
        )

        # Intercept Haoke /todos so bootstrap reload stays deterministic without hitting live Haoke upstream
        page.route(
            "**/api/haoke/todos*",
            lambda route: route.fulfill(
                json={
                    "ok": True,
                    "data": [],
                    "cached": True,
                    "stale": False,
                    "hidden": [],
                    "highlighted": [],
                    "deleted": [],
                    "sync": sync_credibility.evaluate_user(username)["platforms"]["haoke"],
                }
            ),
        )
        _reload_settled(page)

        # Overview KPI & empty state MUST NOT say '全部清零'
        expect(page.locator("#stat-pending-count")).to_have_text("0")
        expect(page.locator("#stat-pending-diff")).to_have_text("暂无已确认待办，部分来源尚未更新")
        expect(page.locator("#stat-pending-diff")).not_to_contain_text("全部清零")
        expect(page.locator("#todo-list")).to_contain_text("暂无已确认待办，部分来源尚未更新")
        expect(page.locator("#todo-list")).to_contain_text("好课有 1 门课程尚未确认")
        expect(page.locator("#list-updated")).to_be_visible()
        expect(page.locator("#list-updated")).to_have_text("好课有 1 门课程尚未确认")

        # Click #list-updated -> opens Connections & Sync directly to Haoke
        page.click("#list-updated")
        expect(page.locator("#dashboard-view-connections")).to_be_visible()
        expect(page.locator("#detail-haoke")).to_be_visible()

        # Wait for /api/haoke/config inline load to finish and verify badge is NOT overwritten to '已连接'
        page.wait_for_load_state("networkidle")
        expect(page.locator("#card-status-haoke")).to_have_text("部分未确认")
        expect(page.locator("#detail-status-badge-haoke")).to_have_text("部分未确认")

        # Detailed sync credibility panel shows coverage, unconfirmed course + reason, retained count & resync button
        detail = page.locator("#sync-detail-haoke")
        expect(detail).to_be_visible()
        expect(detail).to_contain_text("部分未确认")
        expect(detail).to_contain_text("好课有 1 门课程尚未确认")
        expect(detail).to_contain_text("7 / 8 门课程已确认")
        expect(detail).to_contain_text("自动控制原理")
        expect(detail).to_contain_text("第 2 页接口超时")
        expect(detail).to_contain_text("已保护 2 项未确认课程作业")
        expect(detail.locator(".sync-detail-resync-btn")).to_be_visible()

        # Calendar subscription page also displays concise clickable unconfirmed notice
        page.evaluate("switchDashboardView('calendar')")
        expect(page.locator("#dashboard-view-calendar")).to_be_visible()
        cal_notice = page.locator("#calendar-credibility-notice")
        expect(cal_notice).to_be_visible()
        expect(cal_notice).to_contain_text("好课有 1 门课程尚未确认")
        cal_notice.locator("button").click()
        expect(page.locator("#dashboard-view-connections")).to_be_visible()
        expect(page.locator("#detail-haoke")).to_be_visible()
    finally:
        page.close()


def test_r4_ui_stale_ketangpai_and_zhihuishu_reauth_vs_connected_stale(live_app, browser, monkeypatch, test_now):
    """Scenario 3 & 4:
    - Ketangpai 3h old (transient failure) -> Overview shows '课堂派显示的是 3 小时前的数据'.
    - Ketangpai 8h old (stale) -> Overview shows '课堂派显示的是 8 小时前的数据' (never '全部清零').
    - Zhihuishu connected + stale (30h old, NOT expired) -> card shows '数据较旧', NEVER '需重新登录'!
    - Zhihuishu auth_expired -> Overview shows '智慧树需要重新登录 等 2 项' & reauth banner.
    """
    _use_real_platform_stores(monkeypatch)
    # This scenario verifies how cached credibility is rendered without racing
    # the separate automatic retry path covered by bootstrap backend tests.
    monkeypatch.setattr(agent_refresh, "request_unconfirmed_refresh", lambda username, credibility: None)
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        username = _setup_user(page, live_app, "r4stale")
        folder = user_paths.user_dir(username)

        # 1a. Seed Ketangpai with a 3h-old complete sync followed by a transient failure -> "课堂派显示的是 3 小时前的数据"
        ketangpai_client._save_token(username, "fake-ktp-tok")
        write_json_file(folder / "ketangpai_cache.json", {"items": [], "courses": [], "sync_complete": True})
        three_h_ts = (test_now - timedelta(hours=3, minutes=5)).isoformat()
        platform_sync.update(
            username,
            "ketangpai",
            lambda s: s.update({
                "connection_state": "connected",
                "data_state": "cached",
                "sync_state": "transient_failure",
                "last_success_at": three_h_ts,
                "last_complete_sync_at": three_h_ts,
                "last_attempt_at": test_now.isoformat(),
                "consecutive_failures": 1,
                "directory_confirmed": True,
                "expected_scope_count": 2,
                "confirmed_scopes": [{"id": "k1", "name": "力学"}, {"id": "k2", "name": "电工"}],
                "error_message": "上游接口超时",
                "error_code": "upstream_timeout",
                "calendar_eligible": True,
            }),
        )

        # Prevent live Ketangpai upstream call while keeping exact backend sync evaluation at test_now
        page.route(
            "**/api/ketangpai/todos*",
            lambda route: route.fulfill(
                json={
                    "ok": True,
                    "data": [],
                    "cached": True,
                    "stale": False,
                    "hidden": [],
                    "highlighted": [],
                    "deleted": [],
                    "sync": sync_credibility.evaluate_user(username, now=test_now)["platforms"]["ketangpai"],
                }
            ),
        )
        _reload_settled(page)

        expect(page.locator("#list-updated")).to_be_visible()
        expect(page.locator("#list-updated")).to_have_text("课堂派显示的是 3 小时前的数据")
        expect(page.locator("#stat-pending-diff")).to_have_text("暂无已确认待办，部分来源尚未更新")

        # 1b. Seed Ketangpai connected with last_complete_sync_at 8 hours ago (past 6h stale threshold)
        stale_ts = (test_now - timedelta(hours=8, minutes=10)).isoformat()
        platform_sync.update(
            username,
            "ketangpai",
            lambda s: s.update({
                "connection_state": "connected",
                "data_state": "fresh",
                "sync_state": "complete_success",
                "last_success_at": stale_ts,
                "last_complete_sync_at": stale_ts,
                "last_attempt_at": stale_ts,
                "consecutive_failures": 0,
                "error_message": None,
                "error_code": None,
                "directory_confirmed": True,
                "expected_scope_count": 2,
                "confirmed_scopes": [{"id": "k1", "name": "力学"}, {"id": "k2", "name": "电工"}],
                "calendar_eligible": True,
            }),
        )
        _reload_settled(page)

        expect(page.locator("#list-updated")).to_be_visible()
        expect(page.locator("#list-updated")).to_have_text("课堂派显示的是 8 小时前的数据")
        expect(page.locator("#stat-pending-diff")).to_have_text("暂无已确认待办，部分来源尚未更新")
        expect(page.locator("#card-status-ketangpai")).to_have_text("数据较旧")

        # 2. Add Zhihuishu connected-but-stale (30h old, session active) -> MUST show '数据较旧', NOT '需重新登录'!
        zhs_stale_ts = (test_now - timedelta(hours=30, minutes=10)).isoformat()
        zhihuishu_store.save_status(username, {"session": "active", "worker": "idle"})
        zhihuishu_store.save_cache(username, [], fetched_at=1000.0)
        platform_sync.update(
            username,
            "zhihuishu",
            lambda s: s.update({
                "connection_state": "connected",
                "data_state": "fresh",
                "sync_state": "complete_success",
                "last_success_at": zhs_stale_ts,
                "last_complete_sync_at": zhs_stale_ts,
                "last_attempt_at": zhs_stale_ts,
                "consecutive_failures": 0,
                "directory_confirmed": True,
                "expected_scope_count": 1,
                "confirmed_scopes": [{"id": "z1", "name": "大物"}],
                "calendar_eligible": True,
            }),
        )
        _reload_settled(page)
        expect(page.locator("#card-status-zhihuishu")).to_have_text("数据较旧")
        expect(page.locator("#card-status-zhihuishu")).not_to_have_text("需重新登录")

        # Open Connections -> Zhihuishu and confirm loadZhihuishuStatusInline preserves '数据较旧'
        page.evaluate("switchDashboardView('connections'); selectConnectionPlatform('zhihuishu');")
        page.wait_for_load_state("networkidle")
        expect(page.locator("#card-status-zhihuishu")).to_have_text("数据较旧")
        expect(page.locator("#detail-status-badge-zhihuishu")).to_have_text("数据较旧")

        # 3. Now expire Zhihuishu auth -> auth_expired has priority #1 -> Overview shows '智慧树需要重新登录 等 2 项'
        zhihuishu_store.save_status(username, {"session": "need_relogin", "last_error": "会话已过期"})
        platform_sync.record_sync_outcome(
            username,
            "zhihuishu",
            SyncOutcome(
                platform="zhihuishu",
                sync_state="auth_expired",
                has_cache=True,
                scope_kind="course",
                directory_confirmed=False,
                error_code="needs_reauth",
                error_message="登录态已失效，请重新登录",
                needs_reauth=True,
            ),
        )
        _reload_settled(page)
        page.evaluate("switchDashboardView('overview')")
        expect(page.locator("#list-updated")).to_have_text("智慧树需要重新登录 等 2 项")
        expect(page.locator("#card-status-zhihuishu")).to_have_text("需重新登录")
        expect(page.locator("#reauth-attention-banner")).to_be_visible()
        expect(page.locator("#reauth-attention-banner")).to_contain_text("智慧树")
    finally:
        page.close()
