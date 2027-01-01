"""Appearance persists locally without changing data or desktop geometry."""
import re

import pytest
from playwright.sync_api import expect

import browser_env
from test_frontend_playwright import register_dashboard_user


def _set_theme(page, theme):
    page.evaluate("switchDashboardView('settings')")
    page.locator(f'[data-appearance-theme="{theme}"]').click()


def test_theme_persists_across_pages_and_tabs_without_rearranging_dashboard(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, "appearancetheme")
    card = page.locator('.listcard')
    before = card.bounding_box()
    original_color = card.evaluate('(e) => getComputedStyle(e).backgroundColor')
    source_color = page.locator('.ui-source--canvas').first.evaluate('(e) => getComputedStyle(e, "::before").backgroundColor')
    other = page.context.new_page()
    other.goto(live_app)
    _set_theme(page, 'moss')
    expect(other.locator('html')).to_have_attribute('data-theme', 'moss')
    page.evaluate("switchDashboardView('overview')")
    browser_env.wait_for_layout_settled(page)
    after = card.bounding_box()
    # 主题切换只改配色，几何必须逐像素一致；<1px 仅容纳亚像素取整
    assert all(abs(before[key] - after[key]) < 1 for key in ('x', 'y', 'width', 'height'))
    assert card.evaluate('(e) => getComputedStyle(e).backgroundColor') != original_color
    expect(card).to_have_css('background-color', 'rgb(253, 252, 248)')
    expect(page.locator('#academic-sidebar')).to_have_css('background-color', 'rgb(231, 230, 220)')
    assert page.locator('.ui-source--canvas').first.evaluate('(e) => getComputedStyle(e, "::before").backgroundColor') == source_color
    page.reload()
    expect(page.locator('html')).to_have_attribute('data-theme', 'moss')
    page.goto(f'{live_app}/login')
    expect(page.locator('html')).to_have_attribute('data-theme', 'moss')
    page.goto(live_app)
    _set_theme(page, 'blue')
    expect(other.locator('html')).to_have_attribute('data-theme', 'blue')
    expect(page.locator('#academic-sidebar')).to_have_css('background-color', 'rgb(235, 238, 244)')
    _set_theme(page, 'qidi')
    expect(other.locator('html')).to_have_attribute('data-theme', 'qidi')
    expect(page.locator('#academic-sidebar')).to_have_css('background-color', 'rgb(234, 234, 230)')
    page.evaluate("switchDashboardView('overview')")
    expect(card).to_have_css('background-color', original_color)


def test_theme_handles_unavailable_local_storage(live_app, browser):
    page = browser.new_page()
    register_dashboard_user(page, live_app, 'appearancestorage')
    page.add_init_script("Object.defineProperty(window, 'localStorage', {get() {throw new Error('blocked');}})")
    page.reload()
    expect(page.locator('html')).to_have_attribute('data-theme', 'qidi')
    _set_theme(page, 'moss')
    expect(page.locator('html')).to_have_attribute('data-theme', 'moss')
    expect(page.locator('#appearance-status')).to_contain_text('未允许保存')


@pytest.mark.parametrize('width', [390, 768])
def test_mobile_composer_retains_draft_and_failure_then_collapses_after_success(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, f'appearancephone{width}')
    toggle = page.locator('#mobile-add-toggle')
    form = page.locator('#add-todo-form')
    expect(form).to_be_hidden()
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    expect(page.locator('.todo-row').first).to_be_visible()
    page.wait_for_function("""() => {
        const row = document.querySelector('.todo-row');
        const dock = document.querySelector('.mobile-bottom-nav');
        return row?.checkVisibility() && dock?.checkVisibility()
            && row.getBoundingClientRect().bottom <= dock.getBoundingClientRect().top;
    }""")
    toggle.click()
    expect(page.locator('#new-todo-input')).to_be_focused()
    page.fill('#new-todo-input', '主题验收：保留草稿')
    page.keyboard.press('Escape')
    expect(form).to_be_hidden()
    toggle.click()
    expect(page.locator('#new-todo-input')).to_have_value('主题验收：保留草稿')
    page.route('**/api/custom/todos', lambda route: route.fulfill(status=503, json={'error': '暂时无法保存'}))
    page.locator('#btn-add-todo').click()
    expect(page.locator('#add-todo-error')).to_contain_text('暂时无法保存')
    expect(form).to_be_visible()
    expect(page.locator('#new-todo-input')).to_have_value('主题验收：保留草稿')
    page.unroute('**/api/custom/todos')
    page.locator('#btn-add-todo').click()
    expect(form).to_be_hidden()
    expect(page.locator('.todo-row', has_text='主题验收：保留草稿')).to_be_visible()
    expect(toggle).to_be_focused()
    assert page.evaluate('document.documentElement.scrollWidth') <= width
    page.set_viewport_size({'width': 1440, 'height': 900})
    expect(form).to_be_visible()
    expect(toggle).to_be_hidden()


def test_entry_fade_finishes_and_respects_reduced_motion(live_app, browser):
    page = browser.new_page(reduced_motion='no-preference')
    register_dashboard_user(page, live_app, 'appearancemotion')
    workspace = page.locator('.workspace-stack')
    expect(workspace).to_have_css('animation-name', 'workspace-arrive')
    expect(workspace).to_have_css('animation-duration', '0.7s')
    # Replay only within this test to inspect the actual start and middle frames.
    workspace.evaluate('''e => {
        e.style.animationName = 'none'; void e.offsetWidth;
        e.style.animationName = '';
        const animation = e.getAnimations()[0];
        animation.pause(); animation.currentTime = 0;
    }''')
    expect(workspace).to_have_css('opacity', '0')
    expect(workspace).to_have_css('transform', 'matrix(1, 0, 0, 1, 0, 16)')
    workspace.evaluate('e => { e.getAnimations()[0].currentTime = 350; }')
    assert 0 < float(workspace.evaluate('e => getComputedStyle(e).opacity')) < 1
    workspace.evaluate('e => e.getAnimations()[0].play()')
    page.wait_for_function("document.getAnimations().filter(a => a.animationName === 'workspace-arrive').length === 0")
    expect(workspace).to_have_css('opacity', '1')
    expect(workspace).to_have_css('transform', 'none')
    page.locator('[data-dashboard-view="guide"]').click()
    page.locator('[data-open-view="overview"]').first.click()
    assert page.evaluate("document.getAnimations().filter(a => a.animationName === 'workspace-arrive').length") == 0
    page.locator('.weather-campus-option[data-campus="jiading"]').click()
    assert page.evaluate("document.querySelector('.weather-campus-switch .ui-glide-pill')?.getAnimations().length >= 1")
    page.emulate_media(reduced_motion='reduce')
    expect(workspace).to_have_css('animation-name', 'none')


def test_color_mode_follows_system_and_persists_dark_palettes(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, "appearancedark")
    expect(page.locator("html")).to_have_attribute("data-color-mode", "system")
    expect(page.locator("html")).to_have_attribute("data-resolved-scheme", "light")

    page.emulate_media(color_scheme="dark")
    expect(page.locator("html")).to_have_attribute("data-theme", "qidi")
    expect(page.locator("html")).to_have_attribute("data-resolved-scheme", "dark")
    expect(page.locator("#theme-color-meta")).to_have_attribute("content", "#15161a")
    expect(page.locator("body")).to_have_css("background-color", "rgb(21, 22, 26)")
    expect(page.locator(".listcard")).to_have_css("background-color", "rgb(29, 31, 38)")
    expect(page.locator("#academic-sidebar")).to_have_css("background-color", "rgb(27, 27, 28)")

    _set_theme(page, "blue")
    expect(page.locator("html")).to_have_attribute("data-theme", "blue")
    expect(page.locator("#theme-color-meta")).to_have_attribute("content", "#0b0d12")
    expect(page.locator("body")).to_have_css("background-color", "rgb(11, 13, 18)")
    expect(page.locator(".listcard")).to_have_css("background-color", "rgb(21, 25, 35)")
    expect(page.locator("#academic-sidebar")).to_have_css("background-color", "rgb(15, 18, 25)")

    _set_theme(page, "moss")
    expect(page.locator("html")).to_have_attribute("data-theme", "moss")
    expect(page.locator("#theme-color-meta")).to_have_attribute("content", "#0c0d0c")
    expect(page.locator("body")).to_have_css("background-color", "rgb(12, 13, 12)")
    expect(page.locator(".listcard")).to_have_css("background-color", "rgb(23, 25, 23)")
    expect(page.locator("#academic-sidebar")).to_have_css("background-color", "rgb(16, 18, 16)")

    page.locator('[data-color-mode="light"]').click()
    expect(page.locator("html")).to_have_attribute("data-color-mode", "light")
    expect(page.locator("html")).to_have_attribute("data-resolved-scheme", "light")
    page.locator('[data-color-mode="dark"]').click()
    expect(page.locator("html")).to_have_attribute("data-color-mode", "dark")
    expect(page.locator("html")).to_have_attribute("data-resolved-scheme", "dark")

    page.reload()
    expect(page.locator("html")).to_have_attribute("data-theme", "moss")
    expect(page.locator("html")).to_have_attribute("data-color-mode", "dark")
    expect(page.locator("html")).to_have_attribute("data-resolved-scheme", "dark")
    page.goto(f"{live_app}/reset-password")
    expect(page.locator("html")).to_have_attribute("data-resolved-scheme", "dark")


def test_sidebar_collapse_hash_routing_and_shared_feedback_primitives(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, "shellfeedback")

    page.locator("#sidebar-collapse-toggle").click()
    expect(page.locator("#dashboard-shell")).to_have_class(re.compile(r"\bsidebar-collapsed\b"))
    page.reload()
    expect(page.locator("#dashboard-shell")).to_have_class(re.compile(r"\bsidebar-collapsed\b"))

    page.locator('[data-dashboard-view="settings"]').click()
    expect(page).to_have_url(re.compile(r"#settings$"))
    page.locator("#settings-session-disclosure > summary").click()
    expect(page.locator("#revoke-sessions-password")).to_be_visible()

    page.route("**/api/account", lambda route: route.fulfill(status=403, json={"ok": False, "error": "当前密码不正确"}))
    page.locator("#settings-danger-disclosure > summary").click()
    page.fill("#account-delete-password", "wrong-pass")
    page.fill("#account-delete-confirmation", "永久删除")
    page.locator(".settings-danger-button").click()
    page.locator("#ui-confirm-dialog [data-ui-confirm-accept]").click()
    expect(page.locator("#account-delete-status")).to_contain_text("当前密码不正确")
    page.unroute("**/api/account")

    page.go_back()
    expect(page.locator("#dashboard-view-overview")).to_be_visible()
    page.evaluate("focusTargetElement('new-todo-input')")
    expect(page.locator("#new-todo-input")).to_be_focused()

    confirmed = page.evaluate("""async () => {
        window.uiToast.show('已保存更改', { tone: 'success' });
        const trigger = document.getElementById('sidebar-collapse-toggle');
        trigger.focus();
        const pending = window.uiConfirm({
            title: '确认测试',
            message: '验证焦点恢复',
            confirmLabel: '确认',
            cancelLabel: '取消',
        });
        document.querySelector('#ui-confirm-dialog [data-ui-confirm-cancel].ui-button').click();
        const result = await pending;
        return {
            result,
            toastCount: document.querySelectorAll('#ui-toast-region .ui-toast').length,
            activeId: document.activeElement?.id || '',
        };
    }""")
    assert confirmed == {"result": False, "toastCount": 1, "activeId": "sidebar-collapse-toggle"}


def test_qishu_logo_keeps_fixed_brand_colors_across_themes(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, "logobrand")

    def read_logo_palette():
        return page.evaluate("""() => {
            const mark = document.querySelector('#academic-sidebar .qishu-living-mark');
            if (!mark) return null;
            const loopA = mark.querySelector('.q-loop-a ellipse');
            const loopB = mark.querySelector('.q-loop-b ellipse');
            const core = mark.querySelector('.q-core');
            return {
                loopA: getComputedStyle(loopA).stroke,
                loopB: getComputedStyle(loopB).stroke,
                core: getComputedStyle(core).fill,
            };
        }""")

    light_qidi = read_logo_palette()
    assert light_qidi == {
        "loopA": "rgb(41, 53, 118)",
        "loopB": "rgb(138, 43, 125)",
        "core": "rgb(204, 170, 101)",
    }

    for theme in ("blue", "moss"):
        _set_theme(page, theme)
        assert read_logo_palette() == light_qidi

    page.locator('[data-color-mode="dark"]').click()
    expect(page.locator("html")).to_have_attribute("data-resolved-scheme", "dark")
    _set_theme(page, "qidi")
    dark_qidi = read_logo_palette()
    assert dark_qidi == {
        "loopA": "rgb(123, 136, 240)",
        "loopB": "rgb(212, 124, 227)",
        "core": "rgb(223, 190, 122)",
    }

    for theme in ("blue", "moss"):
        _set_theme(page, theme)
        assert read_logo_palette() == dark_qidi


