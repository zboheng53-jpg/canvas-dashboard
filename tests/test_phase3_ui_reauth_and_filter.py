"""Phase 3 UI tests: top needs_reauth banner, item_type filter, and remember_password checkboxes."""
from __future__ import annotations

import json
from playwright.sync_api import expect

import app as dashboard_app
import browser_env
import platform_sync
import zhihuishu_store
from test_visual_regression import register_dashboard_user


def test_reauth_banner_shows_expired_platforms_jumps_and_dismisses_without_losing_state(
    live_app, browser, monkeypatch
):
    monkeypatch.setattr(dashboard_app, "_asset_manifest", {})
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, "reauthui")
        page.wait_for_function("() => window.__bootstrapDone === true")

        # 1. Clean user: no expired platforms -> banner is completely hidden
        banner = page.locator("#reauth-attention-banner")
        expect(banner).to_be_hidden()

        # 2. Mark haoke & zhihuishu as needs_reauth, then reload to consume /api/bootstrap
        platform_sync.record_result(
            username,
            "haoke",
            ok=False,
            has_cache=False,
            error_code="needs_reauth",
            error_message="登录已过期",
            needs_reauth=True,
        )
        monkeypatch.setattr(
            zhihuishu_store,
            "load_status",
            lambda u: {"session": "need_relogin", "last_error": "需重新登录"},
        )

        page.reload()
        page.wait_for_selector(".dashboard-shell")
        page.wait_for_function("() => window.__bootstrapDone === true")
        expect(banner).to_be_visible()
        expect(banner).to_contain_text("好课")
        expect(banner).to_contain_text("智慧树")
        expect(banner.locator('[data-reauth-platform="haoke"]')).to_be_visible()
        expect(banner.locator('[data-reauth-platform="zhihuishu"]')).to_be_visible()

        # 3. Dismiss temporarily -> banner hides, but reauth state is preserved
        page.click("#reauth-banner-dismiss")
        expect(banner).to_be_hidden()
        remaining = page.evaluate("window.getReauthPlatforms()")
        assert "haoke" in remaining
        assert "zhihuishu" in remaining

        # 4. Reload restores banner; clicking jump button opens Connections -> Haoke
        page.reload()
        page.wait_for_selector(".dashboard-shell")
        page.wait_for_function("() => !window.__bootstrapInFlight")
        expect(banner).to_be_visible()
        banner.locator('[data-reauth-platform="haoke"]').click()
        expect(page.locator("#dashboard-view-connections")).to_be_visible()
        expect(page.locator("#detail-haoke")).to_be_visible()
    finally:
        page.close()


def test_item_type_filter_handles_assignments_non_assignments_and_legacy_fallback(
    live_app, browser, monkeypatch
):
    monkeypatch.setattr(dashboard_app, "_asset_manifest", {})
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        register_dashboard_user(page, live_app, "typefilter")
        page.wait_for_function("() => window.__bootstrapDone === true")

        # Inject mixed platform items including legacy item without item_type
        page.evaluate(
            """() => {
                canvasItems = [];
                zhixuemengItems = [];
                zhihuishuItems = [];
                ketangpaiItems = [];
                tongjiojItems = [];
                customItems = [];
                projectItems = [];
                haokeItems = [
                    { id: 101, title: '高数第一章作业', course: '高等数学', due_str: '2026-07-26', due_ts: '2026-07-26T23:59:00+08:00', item_type: 'assignment', type: '作业' },
                    { id: 102, title: '随堂测验一', course: '高等数学', due_str: '2026-07-27', due_ts: '2026-07-27T23:59:00+08:00', item_type: 'quiz', type: '测验' },
                    { id: 103, title: '第三周课件资料', course: '高等数学', due_str: '', due_ts: null, item_type: 'material', type: '资料' },
                    { id: 104, title: '实验课教室变更通知', course: '高等数学', due_str: '', due_ts: null, item_type: 'notice', type: '通知' },
                    { id: 105, title: '课堂签到任务', course: '高等数学', due_str: '', due_ts: null, item_type: 'checkin', type: '签到' },
                    { id: 106, title: '旧版缓存无类型作业', course: '高等数学', due_str: '2026-07-28', due_ts: '2026-07-28T23:59:00+08:00', type: '作业' },
                ];
                haokeHiddenIds = [];
                haokeHighlightedIds = [];
                haokeDeletedIds = [];
                renderUnifiedList({ immediate: true });
            }"""
        )

        # Item type filter is neatly folded inside the 显示来源 drawer until opened
        todo_list = page.locator("#todo-list")
        expect(page.locator("#todo-type-filters")).to_be_hidden()
        expect(page.locator("#todo-manager-type-pill")).to_be_hidden()

        page.locator("#todo-source-manager summary").click()
        expect(page.locator("#todo-type-filters")).to_be_visible()
        browser_env.wait_for_layout_settled(page)
        source_first_box = page.locator('#todo-source-filters [data-todo-source="all"]').bounding_box()
        type_label_box = page.locator(".todo-type-filters__label").bounding_box()
        assert source_first_box is not None and type_label_box is not None
        assert abs(type_label_box["x"] - source_first_box["x"]) <= 1.5
        expect(page.locator("#type-count-all")).to_have_text("6")
        expect(page.locator("#type-count-assignment")).to_have_text("3")
        expect(page.locator("#type-count-non_assignment")).to_have_text("3")
        for title in (
            "高数第一章作业",
            "随堂测验一",
            "第三周课件资料",
            "实验课教室变更通知",
            "课堂签到任务",
            "旧版缓存无类型作业",
        ):
            expect(todo_list).to_contain_text(title)

        # Filter: 作业/测验 (includes assignment, quiz, and legacy fallback)
        page.click('#todo-type-filters [data-todo-item-type="assignment"]')
        expect(page.locator("#todo-manager-type-pill")).to_have_text("作业/测验")
        expect(todo_list).to_contain_text("高数第一章作业")
        expect(todo_list).to_contain_text("随堂测验一")
        expect(todo_list).to_contain_text("旧版缓存无类型作业")
        expect(todo_list).not_to_contain_text("第三周课件资料")
        expect(todo_list).not_to_contain_text("实验课教室变更通知")
        expect(todo_list).not_to_contain_text("课堂签到任务")

        # Filter: 资料/通知/签到
        page.click('#todo-type-filters [data-todo-item-type="non_assignment"]')
        expect(page.locator("#todo-manager-type-pill")).to_have_text("资料/通知/签到")
        expect(todo_list).to_contain_text("第三周课件资料")
        expect(todo_list).to_contain_text("实验课教室变更通知")
        expect(todo_list).to_contain_text("课堂签到任务")
        expect(todo_list).not_to_contain_text("高数第一章作业")
        expect(todo_list).not_to_contain_text("旧版缓存无类型作业")

        # Back to 全部
        page.click('#todo-type-filters [data-todo-item-type="all"]')
        expect(page.locator("#todo-manager-type-pill")).to_be_hidden()
        expect(todo_list).to_contain_text("高数第一章作业")
        expect(todo_list).to_contain_text("第三周课件资料")

        # Mobile open drawer keeps type row aligned inside drawer with zero horizontal overflow
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.locator("#todo-type-filters")).to_be_visible()
        browser_env.wait_for_layout_settled(page)
        mob_src_box = page.locator('#todo-source-filters [data-todo-source="all"]').bounding_box()
        mob_type_box = page.locator(".todo-type-filters__label").bounding_box()
        assert mob_src_box is not None and mob_type_box is not None
        assert abs(mob_type_box["x"] - mob_src_box["x"]) <= 1.5
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        page.close()


def test_zhixuemeng_and_ketangpai_password_login_remember_password_payload(
    live_app, browser, monkeypatch
):
    monkeypatch.setattr(dashboard_app, "_asset_manifest", {})
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    captured = {"zxm": [], "ktp": []}

    def handle_zxm(route):
        captured["zxm"].append(json.loads(route.request.post_data or "{}"))
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": False, "error": "mocked"}),
        )

    def handle_ktp(route):
        captured["ktp"].append(json.loads(route.request.post_data or "{}"))
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": False, "error": "mocked"}),
        )

    try:
        register_dashboard_user(page, live_app, "rempwd")
        page.route("**/api/zhixuemeng/login-password", handle_zxm)
        page.route("**/api/ketangpai/login-password", handle_ktp)

        # Open Connections -> Zhixuemeng
        page.evaluate("switchDashboardView('connections'); selectConnectionPlatform('zhixuemeng');")
        expect(page.locator("#detail-zhixuemeng")).to_be_visible()
        # SMS panel still intact by default
        expect(page.locator("#zxm-sms-login-panel")).to_be_visible()

        # Switch to password login
        page.click("#zxm-tab-btn-pwd")
        expect(page.locator("#zxm-password-login-inline")).to_be_visible()
        zxm_cb = page.locator("#zxm-remember-password-inline")
        expect(zxm_cb).to_be_visible()
        expect(zxm_cb).not_to_be_checked()

        page.fill("#zxm-username-inline", "zxm_user")
        page.fill("#zxm-password-inline", "secret123")
        page.click("#zxm-pwd-login-btn-inline")
        page.wait_for_function("() => document.getElementById('zhixuemeng-error-inline')?.textContent?.includes('mocked')")

        zxm_cb.check()
        expect(zxm_cb).to_be_checked()
        page.click("#zxm-pwd-login-btn-inline")
        page.wait_for_timeout(150)

        assert len(captured["zxm"]) >= 2
        assert captured["zxm"][0]["remember_password"] is False
        assert captured["zxm"][1]["remember_password"] is True

        # Switch to Ketangpai
        page.evaluate("selectConnectionPlatform('ketangpai');")
        expect(page.locator("#detail-ketangpai")).to_be_visible()
        expect(page.locator("#ktp-sms-login-panel")).to_be_visible()

        page.click("#ktp-toggle-login-mode-btn")
        expect(page.locator("#ktp-password-login-inline")).to_be_visible()
        ktp_cb = page.locator("#ktp-remember-password-inline")
        expect(ktp_cb).to_be_visible()
        expect(ktp_cb).not_to_be_checked()

        page.fill("#ktp-username-inline", "ktp_user")
        page.fill("#ktp-password-inline", "secret456")
        page.click("#ktp-pwd-login-btn-inline")
        page.wait_for_function("() => document.getElementById('ketangpai-error-inline')?.textContent?.includes('mocked')")

        ktp_cb.check()
        expect(ktp_cb).to_be_checked()
        page.click("#ktp-pwd-login-btn-inline")
        page.wait_for_timeout(150)

        assert len(captured["ktp"]) >= 2
        assert captured["ktp"][0]["remember_password"] is False
        assert captured["ktp"][1]["remember_password"] is True
    finally:
        page.close()
