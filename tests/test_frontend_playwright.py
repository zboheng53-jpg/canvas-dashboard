from routes import planning as planning_routes
from services import workspace as workspace_service

import json
import os
import re
from datetime import datetime, timedelta
from urllib.parse import unquote

import pytest

import app as dashboard_app
import browser_env
import tongji_timetable

playwright_api = pytest.importorskip("playwright.sync_api")
expect = playwright_api.expect


def register_dashboard_user(page, live_app, username):
    page.goto(f"{live_app}/register")
    page.fill("#register-username", username)
    page.fill("#register-password", "strong-password")
    page.click("#register-form button")
    page.wait_for_url(f"{live_app}/")
    # The dashboard paints its shell first and then fills the platform cards,
    # todo list and side rails from asynchronous refreshes.  Waiting for the
    # layout to settle here removes the race that every geometry assertion
    # downstream used to work around with per-test polling or 4px tolerances.
    browser_env.wait_for_layout_settled(page)


def open_todos(page):
    page.evaluate("switchDashboardView('overview')")
    expect(page.locator("#dashboard-view-overview")).to_be_visible()
    browser_env.wait_for_layout_settled(page)


def test_timetable_dom_reader_ignores_hidden_tables_and_expands_rowspans(browser):
    page = browser.new_page()
    page.set_content("""
      <div style="display:none">
        <table><tr><th>节次/周次</th><th>周一</th><th>周二</th></tr><tr><td>旧课表</td></tr></table>
      </div>
      <table>
        <tr><th>节次/周次</th><th>周一</th><th>周二</th></tr>
        <tr><td>第1节课</td><td rowspan="2">周一课程</td><td>周二第一节</td></tr>
        <tr><td>第2节课</td><td>周二第二节</td></tr>
      </table>
    """)

    assert tongji_timetable._visible_timetable_tables(page) == [[
        ["节次/周次", "周一", "周二"],
        ["第1节课", "周一课程", "周二第一节"],
        ["第2节课", "", "周二第二节"],
    ]]
    page.close()


def test_frontend_new_todo_date_defaults_to_server_today(live_app, browser):
    page = browser.new_page()
    register_dashboard_user(page, live_app, "dateuser")

    due_input = page.locator("#new-todo-due")
    repeat_select = page.locator("#new-todo-repeat")
    expect(due_input).to_have_value("")
    expect(due_input).to_have_attribute("aria-label", "截止日期")
    repeat_select.select_option("weekly")
    expect(due_input).to_have_value("2026-07-09")
    repeat_select.select_option("none")
    expect(due_input).to_have_value("")


def test_frontend_todo_heading_is_centered_in_header(live_app, browser):
    page = browser.new_page()
    register_dashboard_user(page, live_app, "headinguser")

    header_box = page.locator(".listcard .section-header").bounding_box()
    title_box = page.locator(".listcard .section-header h2").bounding_box()
    assert header_box is not None
    assert title_box is not None

    header_center = header_box["y"] + header_box["height"] / 2
    title_center = title_box["y"] + title_box["height"] / 2
    # ±10px 是设计容差：头部含状态行与图标，标题只需视觉居中，
    # 不是逐像素对齐约束。
    assert abs(header_center - title_center) <= 10


@pytest.mark.parametrize("width", [375, 390, 768])
def test_frontend_mobile_header_shows_compact_weather_and_term(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844})
    register_dashboard_user(page, live_app, f"mobileheader{width}")

    expect(page.locator(".weather-desc")).to_be_hidden()
    expect(page.locator(".weather-detail")).to_be_hidden()
    expect(page.locator(".opt1-time")).to_be_hidden()
    expect(page.locator(".opt1-term")).to_be_hidden()
    expect(page.locator(".opt1-date")).to_be_visible()
    expect(page.locator(".opt1-week-pill")).to_be_visible()
    page.wait_for_function("""() => {
      const rect = selector => document.querySelector(selector).getBoundingClientRect();
      const date = rect('.opt1-date'), week = rect('.opt1-week-pill');
      const weather = rect('.opt1-temp-row'), campus = rect('.weather-campus-switch');
      // 2px 仅覆盖亚像素抗锯齿与基线取整；105px 是设计稿对 context-card 的高度上限。
      return Math.abs(date.bottom - week.bottom) <= 2
        && Math.abs((weather.top + weather.bottom) / 2 - (campus.top + campus.bottom) / 2) <= 2
        && weather.top >= date.bottom
        && rect('.context-card').height <= 105
        && document.documentElement.scrollWidth <= innerWidth;
    }""")


def test_frontend_desktop_header_uses_v103_three_part_layout(live_app, browser):
    page = browser.new_page(viewport={"width": 769, "height": 844})
    register_dashboard_user(page, live_app, "desktopheader")

    expect(page.locator(".weather-desc")).to_be_visible()
    expect(page.locator(".weather-detail")).to_be_visible()
    expect(page.locator("#weather-emoji .weather-outline-icon")).to_be_visible()
    expect(page.locator("#sidebar-greeting-icon .weather-outline-icon")).to_be_visible()
    assert page.locator("#weather-emoji").text_content().strip() == ""
    expect(page.locator("#term-info")).to_be_visible()
    expect(page.locator(".opt1-col.left")).to_be_visible()
    expect(page.locator(".opt1-col.center")).to_be_visible()
    expect(page.locator(".opt1-col.right")).to_be_visible()
    assert page.locator(".top-bar.opt1-header").evaluate(
        "element => getComputedStyle(element).display"
    ) == "grid"
    assert page.locator(".opt1-time").evaluate(
        "element => Number.parseFloat(getComputedStyle(element).fontSize)"
    ) >= 30
    assert page.locator(".opt1-week-pill").evaluate(
        "element => getComputedStyle(element).backgroundColor"
    ) != "rgba(0, 0, 0, 0)"


def test_frontend_titles_follow_v103_type_hierarchy(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "seriftitles")

    for selector, expected_font, expected_weight in (
        (".listcard .section-header h2", "Noto Serif SC", "400"),
        ("#long-term-projects-title", "Noto Serif SC", "500"),
        ("#today-schedule-title", "Noto Serif SC", "500"),
    ):
        style = page.locator(selector).evaluate(
            "element => { const style = getComputedStyle(element); return { fontFamily: style.fontFamily, fontWeight: style.fontWeight, letterSpacing: style.letterSpacing }; }"
        )
        assert expected_font in style["fontFamily"]
        assert style["fontWeight"] in ("400", "500", "600", "700")
        ls = style["letterSpacing"]
        if ls != "normal":
            assert float(ls.removesuffix("px")) <= 0


def test_frontend_todo_hover_keeps_content_and_actions_in_place(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "todohovers")

    todo = page.locator("#todo-list .todo-row").first
    title = todo.locator(".item-title")
    dismiss_button = todo.locator(".todo-check-slot .btn-dismiss")
    expect(title).to_be_visible()
    expect(dismiss_button).to_be_visible()
    todo.scroll_into_view_if_needed()

    def read_action_geometry():
        return todo.evaluate(
            """row => {
              const box = selector => {
                const rect = row.querySelector(selector).getBoundingClientRect();
                return {x: rect.x, width: rect.width, height: rect.height};
              };
              return {
                title: box('.item-title'),
                dismiss: box('.todo-check-slot .btn-dismiss')
              };
            }"""
        )

    page.wait_for_function(
        """() => {
          const row = document.querySelector('#todo-list .todo-row');
          const title = row?.querySelector('.item-title')?.getBoundingClientRect();
          const dismiss = row?.querySelector('.todo-check-slot .btn-dismiss')?.getBoundingClientRect();
          return title?.width > 0 && title?.height > 0 && dismiss?.width > 0 && dismiss?.height > 0;
        }"""
    )
    before = read_action_geometry()

    todo.hover()

    after = read_action_geometry()
    assert after["title"]["width"] > 0 and after["title"]["height"] > 0
    assert after["dismiss"]["width"] > 0 and after["dismiss"]["height"] > 0
    # 1px is sub-pixel anti-aliasing of the row border; hover transitions are
    # frozen by the shared context, so the hover state cannot animate geometry.
    browser_env.assert_close(after["title"]["x"], before["title"]["x"], 1, label="hover title x")
    browser_env.assert_close(after["dismiss"]["x"], before["dismiss"]["x"], 1, label="hover dismiss x")


def test_frontend_v2_desktop_shell_uses_bounded_three_column_layout(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "desktopv2")

    sidebar = page.locator("#academic-sidebar")
    workspace = page.locator(".workspace-main")
    right_rail = page.locator("#dashboard-right-rail")
    expect(sidebar).to_be_visible()
    expect(workspace).to_be_visible()
    expect(right_rail).to_be_visible()

    sidebar_box = sidebar.bounding_box()
    workspace_box = workspace.bounding_box()
    right_box = right_rail.bounding_box()
    assert sidebar_box is not None
    assert workspace_box is not None
    assert right_box is not None
    # 1px 内为亚像素抗锯齿误差：布局已在 register_dashboard_user 中稳定
    browser_env.assert_close(sidebar_box["x"], 0, 1, label="侧栏左边界")
    assert 220 <= sidebar_box["width"] <= 260
    assert 800 <= workspace_box["width"] <= 825
    assert 320 <= right_box["width"] <= 360
    assert 20 <= workspace_box["x"] - (sidebar_box["x"] + sidebar_box["width"]) <= 24
    # 设计稿：工作区与右栏间距 16px
    assert 14 <= right_box["x"] - (workspace_box["x"] + workspace_box["width"]) <= 20
    # 设计稿：右栏顶部与底部均留 14px，与主区对称对齐。
    # 容差 1px 只覆盖 Chromium 布局系统的分数像素取整，几何在渲染完成后读取。
    browser_env.assert_close(right_box["y"], 14, 1, label="右栏顶部偏移")
    browser_env.assert_close(
        right_box["y"] + right_box["height"],
        sidebar_box["y"] + sidebar_box["height"] - 14,
        1,
        label="右栏底部偏移",
    )
    rail_cards = right_rail.locator(".rail-card")
    assert rail_cards.count() == 2
    first_rail_box = rail_cards.nth(0).bounding_box()
    second_rail_box = rail_cards.nth(1).bounding_box()
    assert first_rail_box is not None
    assert second_rail_box is not None
    browser_env.assert_close(first_rail_box["width"], second_rail_box["width"], 1, label="右栏卡片宽度")
    assert first_rail_box["y"] + first_rail_box["height"] <= second_rail_box["y"]
    assert second_rail_box["height"] >= 200
    todo_card = page.locator(".workspace-main .listcard")
    expect(todo_card).to_have_css(
        "transform", "none"
    )
    todo_card_box = todo_card.bounding_box()
    assert todo_card_box is not None
    # 设计稿：主卡底部距视口底 14px
    todo_bottom = todo_card_box["y"] + todo_card_box["height"]
    rail_bottom = second_rail_box["y"] + second_rail_box["height"]
    browser_env.assert_close(
        todo_bottom,
        sidebar_box["y"] + sidebar_box["height"] - 14,
        1,
        label="主卡底部偏移",
    )
    browser_env.assert_close(rail_bottom, todo_bottom, 1, label="右栏与主卡底对齐")

    collapse = page.locator("#sidebar-collapse-toggle")
    browser_env.wait_for_layout_settled(page)
    collapse.click()
    expect(collapse).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#dashboard-shell")).to_have_class(re.compile(r"\bsidebar-collapsed\b"))
    # 折叠后的宽度来自 grid-template-columns，Chromium 会为它建立过渡：类名切换
    # 之后必须先等过渡跑完再量宽度，否则读到的是过渡起始值 240px（实测在高负载、
    # 帧节奏变慢时必现，此时类名已是 sidebar-collapsed）。
    browser_env.wait_for_layout_settled(page)
    collapsed_box = sidebar.bounding_box()
    assert collapsed_box is not None
    assert 64 <= collapsed_box["width"] <= 80, f"折叠态侧栏宽度异常: {collapsed_box}"
    expect(sidebar.locator(".sidebar-label").first).to_be_hidden()


def test_frontend_desktop_todo_card_scrolls_without_outgrowing_sidebars(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "todocardscroll")

    page.evaluate(
        """() => {
            document.getElementById('todo-list').innerHTML = Array.from(
                { length: 18 },
                (_, index) => `<div class="ui-list-item todo-row"><span class="item-title">Overflow todo ${index}</span></div>`
            ).join('');
        }"""
    )

    todo_card = page.locator(".workspace-main .listcard")
    todo_list = page.locator("#todo-list")
    sidebar = page.locator("#academic-sidebar")
    expect(todo_list.locator(".todo-row")).to_have_count(18)
    expect(todo_card).to_have_css(
        "transform", "none"
    )
    browser_env.wait_for_layout_settled(page)

    todo_card_box = todo_card.bounding_box()
    sidebar_box = sidebar.bounding_box()
    assert todo_card_box is not None
    assert sidebar_box is not None
    # 设计稿：主卡底部距视口底 14px，容差 1px 仅为亚像素取整
    browser_env.assert_close(
        todo_card_box["y"] + todo_card_box["height"],
        sidebar_box["y"] + sidebar_box["height"] - 14,
        1,
        label="主卡底部偏移",
    )
    assert todo_list.evaluate("element => element.scrollHeight > element.clientHeight")
    assert todo_list.evaluate("element => getComputedStyle(element).overflowY") == "auto"


def test_frontend_overview_rich_content_uses_internal_scroll_regions(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "richoverview")

    page.evaluate(
        """async () => {
          const json = async (url, method = 'GET', body = null) => {
            const response = await fetch(url, {
              method,
              headers: body ? {'Content-Type':'application/json'} : {},
              body: body ? JSON.stringify(body) : null
            });
            if (!response.ok) throw new Error(`${method} ${url}: ${response.status}`);
            return response.json();
          };
          for (let index = 1; index <= 10; index += 1) {
            await json('/api/custom/todos', 'POST', {
              text: `设计验收待办 ${index}`,
              due_date: '2026-07-09',
              labels: index % 2 ? ['课程'] : ['个人']
            });
          }
          const project = (await json('/api/projects', 'POST', {
            name: '毕业设计冲刺',
            objective: '完成真实数据、交互流程和视觉验收',
            due_date: '2026-09-01'
          })).project;
          for (let index = 1; index <= 6; index += 1) {
            await json(`/api/projects/${project.id}/tasks`, 'POST', {
              name: `项目任务 ${index}`,
              due_date: `2026-07-${String(9 + index).padStart(2, '0')}`,
              highlighted: index === 1
            });
          }
          for (let index = 0; index < 14; index += 1) {
            const hour = String(8 + index).padStart(2, '0');
            await json('/api/schedule/one-off', 'POST', {
              title: `今日日程 ${index + 1}`,
              date: '2026-07-09',
              start_time: `${hour}:00`,
              end_time: `${hour}:35`,
              location: index % 2 ? '图书馆' : '教学楼'
            });
          }
          await Promise.all([fetchCustomTodos(), loadProjectOverview(), loadTodaySchedule()]);
        }"""
    )

    expect(page.locator("#todo-list .todo-row").filter(has_text="设计验收待办")).to_have_count(10)
    expect(page.locator("#project-overview-content")).to_contain_text("毕业设计冲刺")
    expect(page.locator("#project-overview-content .track-step-row").first).to_contain_text("项目任务 1")
    expect(page.locator("#project-overview-content .track-rail-item")).to_have_count(1)
    expect(page.locator("#project-overview-content")).not_to_contain_text("项目任务 3")
    expect(page.locator("#dashboard-view-overview #todo-list")).to_be_visible()
    expect(page.locator("#today-schedule-content .period-event--one_off")).to_have_count(14)
    expect(page.locator("#today-schedule-content")).to_contain_text("今日日程 14")

    page.locator("#today-schedule-card").get_by_role("button", name="添加日程").click()
    expect(page.locator("#dashboard-view-overview")).to_be_visible()
    expect(page.locator("#schedule-item-modal")).to_be_visible()
    page.evaluate("closeScheduleItemModal()")
    expect(page.locator("#dashboard-view-overview")).to_be_visible()

    todo_list = page.locator("#todo-list")
    project_content = page.locator("#project-overview-content")
    schedule_content = page.locator("#today-schedule-content")
    assert todo_list.evaluate("element => element.scrollHeight > element.clientHeight")
    assert todo_list.evaluate("element => getComputedStyle(element).overflowY") == "auto"
    assert project_content.evaluate("element => getComputedStyle(element).overflowY") == "auto"
    assert schedule_content.evaluate("element => element.scrollHeight > element.clientHeight")
    assert schedule_content.evaluate("element => getComputedStyle(element).overflowY") == "auto"

    project_content.evaluate(
        """element => {
          const project = element.querySelector('.track-rail-item');
          for (let index = 0; index < 20; index += 1) element.append(project.cloneNode(true));
        }"""
    )
    assert project_content.evaluate("element => element.scrollHeight > element.clientHeight")

    screenshot_path = os.environ.get("CANVAS_RICH_OVERVIEW_SCREENSHOT")
    if screenshot_path:
        page.screenshot(path=screenshot_path, full_page=False)


def test_frontend_v2_narrow_desktop_keeps_right_rail_beside_center(live_app, browser):
    page = browser.new_page(viewport={"width": 1280, "height": 1000})
    register_dashboard_user(page, live_app, "narrowv2")

    sidebar = page.locator("#academic-sidebar")
    workspace = page.locator(".workspace-main")
    right_rail = page.locator("#dashboard-right-rail")
    sidebar_box = sidebar.bounding_box()
    workspace_box = workspace.bounding_box()
    right_box = right_rail.bounding_box()
    assert sidebar_box is not None
    assert workspace_box is not None
    assert right_box is not None
    assert 220 <= sidebar_box["width"] <= 260
    # 设计稿：>921px 保持双栏，1280 时主栏约 632px、右栏 320px 并排
    assert 600 <= workspace_box["width"] <= 700
    assert 300 <= right_box["width"] <= 320
    assert right_box["x"] > workspace_box["x"] + workspace_box["width"]


def test_frontend_v2_sidebar_uses_solid_light_surface(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "lightsidebarv2")
    sidebar = page.locator("#academic-sidebar")
    expect(sidebar).to_be_visible()

    styles = sidebar.evaluate(
        """element => {
            const sidebar = getComputedStyle(element);
            const activeEl = element.querySelector('.sidebar-nav-item.is-active') || element.querySelector('.is-active');
            const active = activeEl ? getComputedStyle(activeEl) : {};
            const user = getComputedStyle(element.querySelector('.sidebar-user'));
            return {
                background: sidebar.backgroundColor,
                activeBackground: active.backgroundColor,
                activeColor: active.color,
                userBorder: user.borderTopWidth,
            };
        }"""
    )
    assert styles["background"] in ("rgb(234, 234, 230)", "rgb(235, 238, 244)", "rgb(255, 255, 255)", "oklch(1 0 89.88)")
    assert styles["activeBackground"] != "rgba(0, 0, 0, 0)"
    assert styles["activeColor"] in ("rgb(34, 44, 100)", "rgb(22, 24, 32)", "rgb(0, 91, 181)", "rgb(22, 28, 38)", "rgb(29, 79, 215)", "rgb(37, 99, 235)", "rgb(47, 111, 228)", "rgb(90, 100, 108)")
    # 设计稿：侧栏底部用户区为透明平面（无顶边框，分隔线在 footer 上）
    assert styles["userBorder"] == "0px"


def test_frontend_console_navigation_groups_features_without_overview_duplicates(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    register_dashboard_user(page, live_app, "consolev2")

    expect(page.locator(".sidebar-nav-group")).to_have_count(4)
    expect(page.locator(".sidebar-section-label")).to_have_text(["工作区", "计划", "管理", "帮助"])
    expect(page.locator("[data-dashboard-view] .sidebar-label")).to_have_text(
        ["今日总览", "日程与课表", "连接与同步", "日历订阅", "Agent 接入", "偏好设置", "上手指南"]
    )
    expect(page.locator("#dashboard-view-overview .login-trigger")).to_have_count(0)
    expect(page.locator("#dashboard-view-overview .account-row")).to_have_count(0)
    expect(page.locator("#dashboard-view-overview #login-cards")).to_have_count(0)

    page.locator('[data-dashboard-view="connections"]').click()
    expect(page.locator("#dashboard-view-connections")).to_be_visible()
    expect(page.locator("#dashboard-view-connections #login-cards")).to_be_visible()
    expect(page.locator("#dashboard-view-connections .connection-platform-item")).to_have_count(6)

    page.locator('[data-dashboard-view="schedule"]').click()
    expect(page.locator("#dashboard-view-schedule")).to_be_visible()
    expect(page.locator("#schedule-timetable-grid")).to_be_visible()
    expect(page.locator("#schedule-week-label")).to_be_visible()

    for view_name in ("overview", "schedule", "connections", "calendar", "agent", "settings", "guide"):
        button = page.locator(f'[data-dashboard-view="{view_name}"]')
        button.click()
        expect(page.locator(f'[data-view-panel="{view_name}"]')).to_be_visible()
        expect(page.locator(".sidebar-nav-item.is-active")).to_have_count(1)
        expect(button).to_have_attribute("aria-current", "page")
        if view_name == "overview":
            expect(page.locator("#dashboard-right-rail")).to_be_visible()
        else:
            expect(page.locator("#dashboard-right-rail")).to_be_hidden()
    page.locator(".sidebar-user").click()
    expect(page.locator("#dashboard-view-settings")).to_be_visible()
    assert page_errors == []


def test_frontend_v2_sidebar_greeting_and_calendar_subscription_page(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "calendarv2")

    expect(page.locator("#sidebar-greeting-title")).to_have_text(re.compile(r"^(早上好|上午好|中午好|下午好|晚上好|夜深了)，$"))
    expect(page.locator("#sidebar-greeting")).to_have_text("calendarv2")
    expect(page.locator(".sidebar-brand-copy small")).to_have_count(0)
    page.locator('[data-dashboard-view="calendar"]').click()
    expect(page.locator("#dashboard-view-calendar")).to_be_visible()
    expect(page.locator("#calendar-subscription-card")).to_be_visible()
    expect(page.locator("#calendar-subscription-panel")).to_have_count(0)
    expect(page.locator("#calendar-subscription-title")).to_have_text("日历订阅")
    expect(page.locator(".calendar-guide .calendar-step")).to_have_count(3)
    expect(page.locator("#calendar-subscription-url-wrap")).to_be_hidden()
    expect(page.locator("#calendar-subscription-open")).to_be_hidden()
    expect(page.locator("#calendar-subscription-revoke")).to_be_hidden()
    expect(page.locator("#calendar-subscription-create")).to_have_css("height", "36px")
    page.locator("#calendar-subscription-create").click()
    expect(page.locator("#calendar-subscription-url")).to_have_value(re.compile(r"/calendar/.+\.ics$"))
    expect(page.locator("#calendar-subscription-open")).to_be_enabled()
    expect(page.locator("#calendar-subscription-revoke")).to_be_visible()
    page.locator("#calendar-subscription-revoke").click()
    confirm_dialog = page.locator("#ui-confirm-dialog")
    expect(confirm_dialog).to_be_visible()
    accept_btn = confirm_dialog.locator("[data-ui-confirm-accept]")
    expect(accept_btn).to_have_text("确认撤销")
    accept_btn.click()
    expect(confirm_dialog).not_to_be_visible()
    expect(page.locator("#calendar-subscription-status")).to_have_text("日历订阅已撤销")


def test_calendar_deep_link_confirms_rotation_after_lazy_status_load(live_app, browser):
    page = browser.new_page()
    register_dashboard_user(page, live_app, "calendarlazy")
    pending, writes = [], []

    def intercept(route):
        if route.request.method == "GET":
            pending.append(route)
        else:
            writes.append(route.request.method)
            route.fulfill(status=500)

    page.route("**/api/apple-calendar/subscription", intercept)
    with page.expect_request("**/api/apple-calendar/subscription"):
        page.goto(f"{live_app}/#calendar")
    page.locator("#calendar-subscription-create").click()
    assert len(pending) == 1 and not writes
    pending[0].fulfill(json={"ok": True, "active": True, "created_at": "2026-07-09T00:00:00Z"})
    dialog = page.locator("#ui-confirm-dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="保留当前").click()
    expect(dialog).to_be_hidden()
    assert not writes


def test_frontend_hides_calendar_view_when_feature_is_disabled(live_app, browser, monkeypatch):
    monkeypatch.setattr(dashboard_app.settings, "APPLE_CALENDAR_ENABLED", False)
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "calendaroffv2")

    expect(page.locator('[data-dashboard-view="calendar"]')).to_have_count(0)
    expect(page.locator("#dashboard-view-calendar")).to_have_count(0)


def test_frontend_source_filters_and_focus_views(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "groupingv2")
    open_todos(page)

    source_filters = page.locator("[data-todo-source]")
    expect(source_filters).to_have_count(9)
    expect(page.locator('[data-todo-source="all"]')).to_have_text("全部 1")
    expect(page.locator('[data-todo-source="canvas"]')).to_have_text("Canvas 1")
    expect(page.locator('[data-todo-source="project"]')).to_contain_text("项目 0")
    expect(page.locator('[data-todo-source="custom"]')).to_have_text("自定义 0")
    expect(page.locator("#todo-source-select option[value='all']")).to_have_text("全部 (1)")
    expect(page.locator("#todo-source-select option[value='canvas']")).to_have_text("Canvas (1)")
    expect(page.locator(".todo-group-heading").first).to_contain_text("以后")
    page.fill("#new-todo-input", "Untagged custom task")
    page.fill("#new-todo-due", "2026-07-12")
    page.click("#add-todo-form button")
    expect(page.locator(".todo-group-heading").filter(has_text="近三天")).to_be_visible()
    page.fill("#new-todo-input", "Tag grouping task #automation")
    page.fill("#new-todo-due", "2026-07-12")
    page.click("#add-todo-form button")
    expect(page.locator("#todo-source-filters .todo-tag-chip", has_text="automation")).to_be_visible()
    expect(page.locator('[data-todo-source="all"]')).to_have_text("全部 3")
    expect(page.locator('[data-todo-source="custom"]')).to_have_text("自定义 1")
    page.select_option("#todo-source-select", "custom")
    expect(page.locator(".todo-row").filter(has_text="Untagged custom task")).to_be_visible()
    expect(page.locator(".todo-row").filter(has_text="Tag grouping task")).to_have_count(0)
    expect(page.locator(".todo-row").filter(has_text="Canvas seeded")).to_have_count(0)
    page.locator("#todo-source-filters .todo-tag-chip", has_text="automation").click()
    expect(page.locator(".todo-row").filter(has_text="Tag grouping task")).to_be_visible()
    expect(page.locator(".todo-row").filter(has_text="Untagged custom task")).to_have_count(0)
    expect(page.locator(".todo-row").filter(has_text="Canvas seeded")).to_have_count(0)

    page.evaluate("switchDashboardView('overview')")
    browser_env.wait_for_layout_settled(page)
    overview_width = page.locator(".workspace-main").bounding_box()["width"]
    page.locator('[data-dashboard-view="connections"]').click()
    expect(page.locator("#dashboard-view-connections")).to_be_visible()
    browser_env.wait_for_layout_settled(page)
    focus_width = page.locator(".workspace-main").bounding_box()["width"]
    assert focus_width > overview_width + 300

    page.locator('[data-dashboard-view="schedule"]').click()
    expect(page.locator("#dashboard-view-schedule")).to_be_visible()
    browser_env.wait_for_layout_settled(page)
    schedule_box = page.locator(".schedule-manager-card").bounding_box()
    assert schedule_box is not None and schedule_box["width"] > 800


def test_frontend_source_labels_follow_connections_and_persist_visibility(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "sourcepreferences")

    visible_filters = page.locator(".todo-source-filter:visible")
    expect(visible_filters).to_have_count(5)
    expect(page.locator('[data-todo-source="canvas"]')).to_be_visible()
    # The shared fixture returns a successful 好课 sync, so it is treated as
    # connected even though it currently has zero assignments.
    expect(page.locator('[data-todo-source="haoke"]')).to_be_visible()
    expect(page.locator('[data-todo-source="zhixuemeng"]')).to_be_hidden()
    expect(page.locator('[data-todo-source="zhihuishu"]')).to_be_hidden()

    page.locator("#todo-source-manager summary").click()
    expect(page.locator(".todo-source-visibility-option:visible")).to_have_count(4)
    browser_env.wait_for_layout_settled(page)
    filter_box = page.locator("#todo-source-filters").bounding_box()
    panel_box = page.locator("#todo-source-manager-panel").bounding_box()
    assert filter_box is not None and panel_box is not None
    assert panel_box["x"] >= filter_box["x"]
    assert panel_box["x"] + panel_box["width"] <= filter_box["x"] + filter_box["width"] + 1
    expect(page.locator("#btn-reset-source-visibility")).to_be_hidden()
    canvas_toggle = page.locator('[data-todo-source-visibility="canvas"]')
    expect(canvas_toggle).to_be_checked()
    canvas_toggle.uncheck()

    expect(page.locator('[data-todo-source="canvas"]')).to_be_hidden()
    expect(page.locator("#btn-reset-source-visibility")).to_be_visible()
    expect(page.locator(".todo-row").filter(has_text="Canvas seeded")).to_be_visible()
    expect(page.locator("#todo-source-manager-status")).to_have_text(re.compile(r"已保存"))

    page.reload()
    expect(page.locator('[data-todo-source="canvas"]')).to_be_hidden()
    expect(page.locator(".todo-row").filter(has_text="Canvas seeded")).to_be_visible()
    page.locator("#todo-source-manager summary").click()
    expect(page.locator('[data-todo-source-visibility="canvas"]')).not_to_be_checked()
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.locator("#todo-source-manager-panel")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.locator("#todo-source-visibility-options").evaluate(
        "element => getComputedStyle(element).gridTemplateColumns.split(' ').length"
    ) == 2
    page.locator("#btn-reset-source-visibility").click()
    expect(page.locator('[data-todo-source-visibility="canvas"]')).to_be_checked()
    expect(page.locator('[data-todo-source="canvas"]')).to_be_visible()
    expect(page.locator("#btn-reset-source-visibility")).to_be_hidden()
    page.keyboard.press("Escape")
    expect(page.locator("#todo-source-manager-panel")).to_be_hidden()


def test_frontend_v2_mobile_menu_placeholders_and_stacked_modules(live_app, browser):
    page = browser.new_page(viewport={"width": 390, "height": 844})
    register_dashboard_user(page, live_app, "mobilev2")

    menu = page.locator("#mobile-menu-toggle")
    sidebar = page.locator("#academic-sidebar")
    expect(menu).to_be_visible()
    expect(menu).to_have_attribute("aria-expanded", "false")
    expect(sidebar).to_have_attribute("aria-hidden", "true")

    project_card = page.locator("#long-term-projects-card")
    schedule_card = page.locator("#today-schedule-card")
    project_box = project_card.bounding_box()
    schedule_box = schedule_card.bounding_box()
    workspace_box = page.locator(".workspace-main").bounding_box()
    assert project_box is not None
    assert schedule_box is not None
    assert workspace_box is not None
    assert project_box["y"] >= workspace_box["y"] + workspace_box["height"]
    assert schedule_box["y"] > project_box["y"] + project_box["height"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    menu.click()
    expect(menu).to_have_attribute("aria-expanded", "true")
    expect(sidebar).to_have_attribute("aria-hidden", "false")
    page.locator('[data-dashboard-view="schedule"]').click()
    expect(page.locator("#dashboard-view-schedule")).to_be_visible()
    expect(page.locator("#dashboard-view-overview")).to_be_hidden()
    expect(page.locator("#dashboard-right-rail")).to_be_hidden()
    expect(menu).to_have_attribute("aria-expanded", "false")


def test_frontend_schedule_management_renders_today_busy_item(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "schedulev2")
    page.locator('[data-dashboard-view="schedule"]').click()
    expect(page.locator("#dashboard-view-schedule")).to_be_visible()
    page.click("#btn-add-schedule-item")
    expect(page.locator("#schedule-item-modal")).to_be_visible()
    page.check('#schedule-modal-form input[value="one-off"]')
    page.fill('#schedule-modal-form [name="title"]', "实验室值班")
    page.fill('#schedule-modal-form [name="date"]', "2026-07-09")
    page.fill('#schedule-modal-form [name="start_time"]', "18:00")
    page.fill('#schedule-modal-form [name="end_time"]', "19:00")
    page.click('#schedule-modal-form .btn-submit')
    page.wait_for_function("() => scheduleData?.items?.one_off?.some(item => item.title === '实验室值班')")
    expect(page.locator("#schedule-timetable-grid")).to_contain_text("实验室值班")
    page.locator('[data-dashboard-view="overview"]').click()
    expect(page.locator("#today-schedule-content")).to_contain_text("实验室值班")


@pytest.mark.now("2026-07-23T17:26:00+08:00")
def test_frontend_schedule_is_fixed_height_precise_and_editable(live_app, browser):
    page = browser.new_page(viewport={"width": 2048, "height": 1110})
    register_dashboard_user(page, live_app, "scheduleworkspace")
    page.locator('[data-dashboard-view="schedule"]').click()

    expect(page.locator("#schedule-scroll-viewport")).to_be_visible()
    expect(page.locator("#schedule-management-open")).to_be_visible()
    expect(page.locator("#schedule-import-button")).to_be_hidden()
    expect(page.locator(".schedule-range-hint")).to_have_count(0)
    expect(page.locator(".schedule-header-actions > button")).to_have_count(2)
    browser_env.wait_for_layout_settled(page)
    assert page.locator(".schedule-header-actions > button").evaluate_all(
        """buttons => {
          const boxes = buttons.map(button => button.getBoundingClientRect());
          // 按钮高度设计值 36px，±2px 只覆盖亚像素取整与边框渲染差异。
          return buttons[0].id === 'schedule-management-open'
            && buttons[1].id === 'btn-add-schedule-item'
            && Math.abs(boxes[0].height - 36) <= 2
            && Math.abs(boxes[1].height - 36) <= 2;
        }"""
    )
    page.wait_for_selector(".period-cell")
    expect(page.locator("#schedule-timetable-grid.period-grid")).to_be_visible()
    expect(page.locator("#schedule-timetable-grid .period-cell")).to_have_count(21)
    expect(page.locator("#schedule-timetable-grid .period-label")).to_have_count(3)

    page.locator("#schedule-management-open").click()
    expect(page.locator("#schedule-management-modal")).to_be_visible()
    expect(page.locator("#schedule-refresh-button")).to_be_visible()
    expect(page.locator("#schedule-header-clear-btn")).to_have_count(0)
    expect(page.locator("#schedule-management-clear-wrap")).to_be_hidden()
    page.locator("#schedule-import-alt-disclosure > summary").click()
    expect(page.locator("#schedule-import-button")).to_be_visible()
    expect(page.locator(".schedule-download-link")).to_be_visible()
    page.locator("#schedule-management-modal .schedule-modal-close").click()
    assert page.evaluate("document.documentElement.scrollHeight <= window.innerHeight + 2")

    wednesday_evening = page.locator('.period-cell[data-date="2026-07-22"][data-period="eve"]')
    wednesday_evening.locator(".period-add").click()
    expect(page.locator("#schedule-item-modal")).to_be_visible()
    expect(page.locator('#schedule-modal-form input[value="one-off"]')).to_be_checked()
    expect(page.locator('#schedule-modal-form [name="date"]')).to_have_value("2026-07-22")
    expect(page.locator('#schedule-modal-form [name="start_time"]')).to_have_value("19:00")
    page.fill('#schedule-modal-form [name="title"]', "蓝桥杯讨论")
    page.fill('#schedule-modal-form [name="location"]', "图书馆")
    page.fill('#schedule-modal-form [name="start_time"]', "19:15")
    page.fill('#schedule-modal-form [name="end_time"]', "20:05")
    page.click('#schedule-modal-form .btn-submit')

    card = page.locator('.period-event--one_off').filter(has_text="蓝桥杯讨论")
    expect(card).to_be_visible()
    expect(card).to_contain_text("图书馆")
    expect(card).to_contain_text("19:15–20:05")
    card.click()
    expect(page.locator("#schedule-modal-title")).to_have_text("编辑日程")
    expect(page.locator('#schedule-modal-form [name="location"]')).to_have_value("图书馆")
    expect(page.locator("#schedule-item-delete")).to_be_visible()


def test_frontend_schedule_uses_one_academic_week_for_all_seven_days(live_app, browser):
    context = browser.new_context(timezone_id="Asia/Shanghai", viewport={"width": 1440, "height": 1000})
    page = context.new_page()
    register_dashboard_user(page, live_app, "scheduleweek")

    result = page.evaluate(
        """() => ({
          fromDates: Array.from(
            {length: 7},
            (_, day) => calculateWeekNumber(new Date(2026, 5, 22 + day), '2026-03-02')
          ),
          fromISOStrings: Array.from(
            {length: 7},
            (_, day) => calculateWeekNumber(`2026-06-${String(22 + day).padStart(2, '0')}`, '2026-03-04')
          ),
          formattedDates: Array.from(
            {length: 7},
            (_, day) => formatDateISO(new Date(2026, 5, 22 + day))
          ),
          weekDates: getWeekDates(0).map((d) => calculateWeekNumber(d, '2026-03-02')),
        })"""
    )

    assert result["fromDates"] == [17, 17, 17, 17, 17, 17, 17]
    assert result["fromISOStrings"] == [17, 17, 17, 17, 17, 17, 17]
    assert result["formattedDates"] == [f"2026-06-{22 + day:02d}" for day in range(7)]
    assert len(set(result["weekDates"])) == 1
    context.close()


@pytest.mark.now("2026-03-02T12:00:00+08:00")
def test_imported_reference_timetable_renders_weeks_1_to_16(live_app, browser, monkeypatch):
    reference = [
        ("高级语言程序设计实验", "CST160202", "星期三 5-6节 [7-16],星期三 5-6节 [1-6]"),
        ("高等数学(B)下", "CMS120407", "星期三 3-4节 [1, 3, 5, 7, 9, 11, 13, 15],星期一 1-2节 [1-16],星期五 5-6节 [1-16]"),
        ("体育(2)", "DPE1102A4", "星期四 3-4节 [1-16]"),
        ("高级语言程序设计", "CST120102", "星期一 3-4节 [1-16]"),
        ("普通物理(卓)下", "PSE121601", "星期四 1-2节 [1-16],星期三 7-8节 [2-16双]"),
        ("物理实验(卓)下", "PSE161001", "星期五 1-2节 [1-16]"),
        ("普通化学(卓)", "CSE121003", "星期二 1-2节 [1-16],星期三 7-8节 [1, 3, 5, 7, 9, 11, 13, 15]"),
        ("线性代数(荣)", "CMS121702", "星期一 9-11节 [1-16],星期五 3-4节 [1-16]"),
        ("工程智能基础", "QDC190111", "星期一 5-8节 [4],星期四 5-8节 [7-8],星期一 5-8节 [7-8],星期一 5-8节 [5-6],星期一 5-8节 [11-16],星期四 5-8节 [9-10],星期一 5-8节 [9-10],星期一 5-8节 [1-3],星期四 5-8节 [1-4],星期四 5-8节 [11-16],星期四 5-8节 [5-6]"),
        ("中国近现代史纲要", "CMA110111", "星期三 9-11节 [1-16]"),
        ("形势与政策(2)", "CMA110421", "星期二 7-8节 [11-14]"),
    ]
    courses = [
        {"id": code, "name": name, "code": code, "sessions": tongji_timetable.parse_time_segments(raw_time)}
        for name, code, raw_time in reference
    ]
    monkeypatch.setattr(
        tongji_timetable,
        "fetch_selected_courses_from_cdp",
        lambda endpoint: courses,
    )
    monkeypatch.setattr(workspace_service, "get_term_info", lambda *_: ("2025-2026学年 第二学期", 1, "2026-03-02"))
    monkeypatch.setattr(planning_routes, "get_term_info", lambda *_: ("2025-2026学年 第二学期", 1, "2026-03-02"))

    monkeypatch.setattr(dashboard_app.tongji_login_sessions, "session_for_token",
                        lambda token: {"username": "referenceweeks", "debug_port": 6301})
    monkeypatch.setattr(dashboard_app.tongji_login_sessions, "stop_session", lambda *args: True)

    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "referenceweeks")
    result = page.evaluate("""async () => {
      const response = await fetch('/api/schedule/login-session/reference-token/complete', {method: 'POST'});
      return {status: response.status, body: await response.json()};
    }""")
    assert result["status"] == 200
    assert len(result["body"]["courses"]["courses"]) == 11
    page.locator('[data-dashboard-view="schedule"]').click()
    page.wait_for_function("() => scheduleData !== null")

    always = {
        (0, "高等数学(B)下", "08:00 - 09:35"),
        (0, "高级语言程序设计", "10:00 - 11:35"),
        (0, "工程智能基础", "13:30 - 17:05"),
        (0, "线性代数(荣)", "18:30 - 20:55"),
        (1, "普通化学(卓)", "08:00 - 09:35"),
        (2, "高级语言程序设计实验", "13:30 - 15:05"),
        (2, "中国近现代史纲要", "18:30 - 20:55"),
        (3, "普通物理(卓)下", "08:00 - 09:35"),
        (3, "体育(2)", "10:00 - 11:35"),
        (3, "工程智能基础", "13:30 - 17:05"),
        (4, "物理实验(卓)下", "08:00 - 09:35"),
        (4, "线性代数(荣)", "10:00 - 11:35"),
        (4, "高等数学(B)下", "13:30 - 15:05"),
    }
    for week in range(1, 17):
        page.evaluate("async week => { currentScheduleWeekOffset = week - 1; await renderScheduleManager(scheduleData); }", week)
        page.wait_for_selector(".period-cell")
        actual = {
            tuple(item)
            for item in page.evaluate("""() => {
              const dates = getWeekDates(currentScheduleWeekOffset).map(formatDateISO);
              const events = [];
              document.querySelectorAll('.period-cell').forEach(cell => {
                const day = dates.indexOf(cell.dataset.date);
                cell.querySelectorAll('.period-event--course').forEach(card => {
                  const title = card.querySelector('.period-event-title')?.textContent.trim() || '';
                  let time = card.querySelector('.period-event-time')?.textContent.trim() || '';
                  time = time.replace('–', ' - ');
                  events.push([day, title, time]);
                });
              });
              return events;
            }""")
        }
        expected = set(always)
        if week % 2:
            expected.add((2, "高等数学(B)下", "10:00 - 11:35"))
            expected.add((2, "普通化学(卓)", "15:30 - 17:05"))
        else:
            expected.add((2, "普通物理(卓)下", "15:30 - 17:05"))
        if 11 <= week <= 14:
            expected.add((1, "形势与政策(2)", "15:30 - 17:05"))
        assert actual == expected, f"第{week}周前端显示与参考课表不一致"
    page.close()


def test_frontend_timetable_login_opens_vnc_directly(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "timetablelogin")
    page.locator('[data-dashboard-view="schedule"]').click()
    expect(page.locator("#tongji-timetable-login-modal")).to_have_count(0)
    expect(page.locator("#schedule-refresh-button")).to_have_attribute("onclick", "openTongjiLoginSession()")
    expect(page.locator("#schedule-refresh-button")).to_have_text("统一身份认证登录")


def test_frontend_projects_create_without_automatic_main_and_preserve_failed_edit(live_app, browser):
    page = browser.new_page(viewport={"width": 390, "height": 844})
    register_dashboard_user(page, live_app, "projectsv2")
    expect(page.locator("#project-overview-content")).to_contain_text("暂无长期主线")
    page.locator("#project-overview-content").get_by_role("button", name="新建主线", exact=True).click()
    expect(page.locator("#track-editor-dialog")).to_be_visible()
    page.fill('#track-editor-form [name="name"]', "毕业设计")
    page.fill('#track-editor-form [name="objective"]', "完成可演示的自动化系统")
    page.locator('#track-editor-form [type="submit"]').click()
    expect(page.locator("#project-overview-content")).to_contain_text("毕业设计")
    expect(page.locator("#project-overview-content")).not_to_contain_text("天未推进")

    page.locator("#project-overview-content .track-rail-name-btn", has_text="毕业设计").click()
    expect(page.locator("#track-drawer-dialog")).to_be_visible()
    expect(page.locator("#track-drawer-detail")).to_contain_text("完成可演示的自动化系统")

    page.route(
        "**/api/tracks/*",
        lambda route: route.abort()
        if route.request.method == "PUT"
        else route.continue_(),
    )
    page.route(
        "**/api/projects/*",
        lambda route: route.abort()
        if route.request.method == "PUT"
        else route.continue_(),
    )
    page.evaluate("openTrackEditorModal(selectedProjectId)")
    page.fill('#track-editor-form [name="name"]', "保留的主线名称")
    page.locator('#track-editor-form [type="submit"]').click()
    expect(page.locator('#track-editor-form [name="name"]')).to_have_value("保留的主线名称")
    expect(page.locator("#track-editor-error")).to_contain_text("当前输入已保留")


def test_frontend_project_main_card_groups_tasks_and_todo_jump(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "projectflow")
    page.evaluate("""
      async () => {
        const json = async (url, method = 'GET', body = null) => {
          const response = await fetch(url, {
            method,
            headers: body ? {'Content-Type':'application/json'} : {},
            body: body ? JSON.stringify(body) : null
          });
          return response.json();
        };
        const project = (await json('/api/projects', 'POST', {
          name:'Python 学习',
          objective:'能够完成数学建模数据处理',
          due_date:'2026-09-01'
        })).project;
        await json(`/api/projects/${project.id}/tasks`, 'POST', {
          name:'完成 NumPy 数组练习',
          due_date:'2026-07-10',
          highlighted:true
        });
        await json(`/api/projects/${project.id}/tasks`, 'POST', {name:'复习 pandas', due_date:'2026-07-11', commitment:'obligation'});
        await json(`/api/projects/${project.id}/tasks`, 'POST', {name:'无日期任务'});
        await json(`/api/projects/${project.id}/tasks`, 'POST', {name:'另一项无日期任务'});
        await Promise.all([loadProjectOverview(), fetchProjectTodos()]);
      }
    """)

    expect(page.locator("#project-overview-content")).to_contain_text("Python 学习")
    expect(page.locator("#project-overview-content .track-step-title-btn").first).to_contain_text("完成 NumPy 数组练习")

    page.select_option("#todo-source-select", "project")
    expect(page.locator("#todo-list .todo-row")).to_have_count(2)
    expect(page.locator("#todo-list .todo-row").filter(has_text="复习 pandas")).to_have_count(1)
    project_task = page.locator("#todo-list .todo-row").filter(has_text="完成 NumPy 数组练习")
    expect(project_task).to_be_visible()
    expect(project_task.locator(".item-desktop-actions .btn-delete")).to_have_count(1)
    project_task.locator(".project-todo-link").click()
    expect(page.locator("#track-drawer-dialog")).to_be_visible()
    expect(page.locator("#track-drawer-detail")).to_contain_text("Python 学习")

    page.locator('#track-drawer-detail').get_by_role('checkbox', name='完成步骤：完成 NumPy 数组练习', exact=True).check()
    history = page.locator('#track-drawer-detail .track-drawer-completed')
    expect(history).to_contain_text('已完成步骤')
    expect(history).not_to_have_attribute('open', '')
    history.locator('> summary').click()
    expect(history.locator('.track-drawer-step-row')).to_have_count(1)
    expect(history).to_contain_text('完成 NumPy 数组练习')


@pytest.mark.parametrize("width", [375, 390, 768])
def test_frontend_projects_narrow_screen_has_no_horizontal_overflow(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844})
    register_dashboard_user(page, live_app, f"projectmobile{width}")
    page.locator("#project-overview-content").get_by_role("button", name="新建主线", exact=True).click()
    page.fill('#track-editor-form [name="name"]', "窄屏长期主线")
    page.locator('#track-editor-form [type="submit"]').click()
    expect(page.locator("#project-overview-content")).to_contain_text("窄屏长期主线")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_frontend_right_rail_distinguishes_loading_failures_from_empty_states(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    page.route(
        "**/api/bootstrap*",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"ok":false,"error":"unavailable"}',
        ),
    )
    page.route(
        "**/api/tracks/overview",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"ok":false,"error":"unavailable"}',
        ),
    )
    page.route(
        "**/api/projects/overview",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"ok":false,"error":"unavailable"}',
        ),
    )
    page.route(
        "**/api/agenda*",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"ok":false,"error":"unavailable"}',
        ),
    )

    register_dashboard_user(page, live_app, "railerrorsv2")

    expect(page.locator("#project-overview-content")).to_contain_text("长期主线加载失败")
    expect(page.locator("#today-schedule-content")).to_contain_text("日程加载失败")


@pytest.mark.parametrize("width", [375, 390, 768])
def test_frontend_mobile_alignment_places_controls_on_the_right(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844})
    register_dashboard_user(page, live_app, f"alignment{width}")
    page.locator("#mobile-add-toggle").click()
    page.fill("#new-todo-input", "Alignment task #label")
    page.click("#add-todo-form button")

    item = page.locator(".todo-row-wrap").filter(has_text="Alignment task")
    expect(item).to_be_visible()
    title_loc = item.locator(".item-title")
    subtask_loc = item.locator(".item-subtask-slot")
    expect(title_loc).to_be_visible()
    expect(subtask_loc).to_be_visible()
    # Platform refresh can replace rows between separate geometry reads.
    # Assert the same alignment constraints from one connected DOM frame.
    page.wait_for_function("""() => {
      const item = [...document.querySelectorAll('.todo-row-wrap')].find(e => e.textContent.includes('Alignment task'));
      if (!item?.checkVisibility()) return false;
      const rect = (selector, parent = document) => parent.querySelector(selector).getBoundingClientRect();
      const title = rect('.item-title', item), subtask = rect('.item-subtask-slot', item);
      const heading = rect('.listcard .section-header h2'), header = rect('.listcard .section-header');
      const emoji = rect('.weather-emoji'), temp = rect('.weather-temp');
      // 35px 是「标题大致落在头部中线」的设计容差（头部含状态行、图标与换行），
      // 5px 是天气图标与温度文字的中线对齐容差；两者都不是逐像素约束。
      return title.width > 0 && subtask.width > 0 && subtask.x > title.x
        && Math.abs((heading.y + heading.height / 2) - (header.y + header.height / 2)) <= 35
        && emoji.x < temp.x
        && Math.abs((emoji.y + emoji.height / 2) - (temp.y + temp.height / 2)) <= 5;
    }""")


@pytest.mark.parametrize("width", [375, 390, 768])
def test_frontend_mobile_todo_layout_is_compact_and_tappable(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844})
    register_dashboard_user(page, live_app, f"mobiletodo{width}")
    page.locator("#mobile-add-toggle").click()
    browser_env.wait_for_layout_settled(page)

    todo = page.locator(".todo-row").first
    expect(todo).to_have_css("display", re.compile(r"^(grid|flex)$"))
    assert page.evaluate("document.documentElement.scrollWidth") <= width

    todo_input_box = page.locator("#new-todo-input").bounding_box()
    date_input_box = page.locator("#new-todo-due").bounding_box()
    add_button_box = page.locator("#add-todo-form button").bounding_box()
    assert todo_input_box is not None
    assert date_input_box is not None
    assert add_button_box is not None
    assert date_input_box["y"] > todo_input_box["y"]
    assert add_button_box["y"] > todo_input_box["y"]
    assert todo_input_box["width"] >= 200
    expect(todo.locator(".item-course")).to_be_hidden()

    trigger = todo.locator(".mobile-action-trigger")
    expect(trigger).to_be_visible()
    trigger_box = trigger.bounding_box()
    assert trigger_box is not None
    assert trigger_box["width"] >= 35.9
    assert trigger_box["height"] >= 35.9
    trigger.click()

    mobile_actions = todo.locator(".item-mobile-actions")
    expect(mobile_actions).to_be_visible()
    for selector, handler_name in (
        (".btn-flag", "toggleHighlight"),
        (".btn-delete", "toggleCanvasDelete"),
    ):
        button = mobile_actions.locator(selector)
        button_box = button.bounding_box()
        assert button_box is not None
        assert button_box["width"] >= 23.9
        assert button_box["height"] >= 23.9
        onclick = button.get_attribute("onclick")
        assert onclick is not None
        assert handler_name in onclick
    dismiss_btn = todo.locator(".todo-check-slot .btn-dismiss")
    dismiss_box = dismiss_btn.bounding_box()
    assert dismiss_box is not None
    assert dismiss_box["width"] >= 17.9
    assert dismiss_box["height"] >= 17.9
    assert "togglePlatformCompletion" in (dismiss_btn.get_attribute("onclick") or "")

    page.fill("#new-todo-input", "Mobile labels #lab")
    page.click("#add-todo-form button")
    custom_item = page.locator(".todo-row-wrap").filter(has_text="Mobile labels")
    expect(custom_item).to_be_visible()
    expect(custom_item.locator(".label-badge")).to_be_hidden()
    expect(custom_item.locator(".subtask-toggle")).to_be_visible()
    page.wait_for_function("""() => {
      const item = [...document.querySelectorAll('.todo-row-wrap')].find(e => e.textContent.includes('Mobile labels'));
      const rect = item?.querySelector('.subtask-toggle')?.getBoundingClientRect();
      return rect && rect.width >= 35.9 && rect.height >= 35.9;
    }""")

    long_label = "x" * 240
    page.locator("#mobile-add-toggle").click()
    page.fill("#new-todo-input", f"Mobile long label #{long_label}")
    page.click("#add-todo-form button")
    long_label_item = page.locator(".todo-row-wrap").filter(has_text="Mobile long label")
    expect(long_label_item.locator(".label-badge")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth") <= width

    page.click("#mobile-menu-toggle")
    page.click('[data-dashboard-view="connections"]')
    login_cards = page.locator("#login-cards")
    expect(login_cards).to_have_css("display", re.compile(r"^(grid|flex)$"))


def test_frontend_connections_workspace_uses_aligned_master_detail_layout(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "connectionslayout")
    page.locator('[data-dashboard-view="connections"]').click()

    manager = page.locator(".connections-manager-card")
    sidebar = page.locator("#academic-sidebar")
    list_panel = page.locator(".connections-list-panel")
    detail_panel = page.locator(".connections-detail-panel")
    expect(manager).to_be_visible()
    expect(list_panel).to_be_visible()
    expect(detail_panel).to_be_visible()
    browser_env.wait_for_layout_settled(page)

    manager_box = manager.bounding_box()
    sidebar_box = sidebar.bounding_box()
    list_box = list_panel.bounding_box()
    detail_box = detail_panel.bounding_box()
    assert manager_box is not None and sidebar_box is not None
    assert list_box is not None and detail_box is not None
    # 功能页主卡顶部与底部均留 14px，与总览及侧栏对称对齐；
    # 容差 1px 只覆盖亚像素取整，布局在渲染完成后读取。
    browser_env.assert_close(manager_box["y"], 14, 1, label="功能页主卡顶部偏移")
    browser_env.assert_close(
        manager_box["y"] + manager_box["height"],
        sidebar_box["y"] + sidebar_box["height"] - 14,
        1,
        label="功能页主卡底部偏移",
    )
    assert abs((list_box["y"] + list_box["height"]) - (detail_box["y"] + detail_box["height"])) < 1

    cards = page.locator("#login-cards .connection-platform-item")
    expect(cards).to_have_count(6)
    assert page.locator("#login-cards .connection-platform-action").count() == 0
    for index in range(6):
        card = cards.nth(index)
        assert card.evaluate("element => getComputedStyle(element).display") == "flex"
        title_box = card.locator(".connection-platform-title").bounding_box()
        status_box = card.locator(".connection-platform-status").bounding_box()
        assert title_box is not None and status_box is not None
        assert abs((title_box["y"] + title_box["height"] / 2) - (status_box["y"] + status_box["height"] / 2)) < 1

    cards.first.click()
    expect(page.locator("#detail-canvas")).to_be_visible()
    expect(page.locator("#schedule-refresh-button")).to_have_text("统一身份认证登录")
    input_box = page.locator("#feed-url-input-inline").bounding_box()
    button_box = page.locator("#canvas-setup-form-inline button").bounding_box()
    assert input_box is not None and button_box is not None
    assert abs((input_box["y"] + input_box["height"] / 2) - (button_box["y"] + button_box["height"] / 2)) < 1
    assert button_box["width"] >= 100



def test_frontend_connection_actions_stay_with_the_selected_platform(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "connectionactions")
    page.locator('[data-dashboard-view="connections"]').click()

    for platform in ("canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"):
        page.locator(f'#login-cards [data-platform="{platform}"]').click()
        selected_detail = page.locator(f"#detail-{platform}")
        selected_actions = selected_detail.locator(
            f'[data-platform-actions="{platform}"]'
        )

        expect(selected_detail).to_be_visible()
        expect(selected_actions).to_have_count(1)
        # conftest stubs canvas/haoke/zhixuemeng(cache)/zhihuishu(session=ok) as configured/cached;
        # unconfigured platforms (ketangpai/tongjioj) hide data actions.
        if platform in ("canvas", "haoke", "zhixuemeng", "zhihuishu"):
            expect(selected_actions).to_be_visible()
            expect(page.locator('.connection-data-actions:visible')).to_have_count(1)
        else:
            expect(selected_actions).to_be_hidden()
            expect(page.locator('.connection-data-actions:visible')).to_have_count(0)
        assert page.evaluate(
            "([detail, actions]) => detail.contains(actions)",
            [selected_detail.element_handle(), selected_actions.element_handle()],
        )
        assert page.evaluate("document.documentElement.scrollWidth") <= 1440


@pytest.mark.parametrize("mode", ["iam", "local"])
def test_tongjioj_login_submits_once(live_app, browser, mode):
    page = browser.new_page()
    register_dashboard_user(page, live_app, "ojlogin" + mode)
    page.locator('[data-dashboard-view="connections"]').click()
    page.locator('#login-cards [data-platform="tongjioj"]').click()
    calls = []

    def reject_login(route):
        calls.append(route.request.url)
        route.fulfill(status=200, json={"ok": False, "error": "测试登录失败"})

    page.route("**/api/tongjioj/login-" + mode, reject_login)
    if mode == "iam":
        page.locator("#tjoj-student-id-inline").fill("student")
        page.locator("#tjoj-iam-password-inline").fill("password")
    else:
        page.locator("#tjoj-tab-btn-local").click()
        page.locator("#tjoj-username-inline").fill("student")
        page.locator("#tjoj-local-password-inline").fill("password")
    page.locator(f"#tjoj-{mode}-form-inline button[type=submit]").click()
    expect(page.locator("#tongjioj-error-inline")).to_have_text("测试登录失败")
    assert len(calls) == 1
    page.close()


def test_frontend_connections_detail_scrolls_inside_fixed_workspace(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 720})
    register_dashboard_user(page, live_app, "connectionscroll")
    page.locator('[data-dashboard-view="connections"]').click()
    page.locator('#login-cards [data-platform="zhihuishu"]').click()

    sidebar = page.locator("#academic-sidebar")
    manager = page.locator(".connections-manager-card")
    detail_panel = page.locator(".connections-detail-panel")
    expect(sidebar).to_be_visible()
    expect(manager).to_be_visible()
    expect(detail_panel).to_be_visible()
    browser_env.wait_for_layout_settled(page)

    sidebar_box = sidebar.bounding_box()
    manager_box = manager.bounding_box()
    assert sidebar_box is not None and manager_box is not None
    # 功能页主卡顶部与底部均留 14px，容差 1px 仅为亚像素取整
    browser_env.assert_close(manager_box["y"], 14, 1, label="功能页主卡顶部偏移")
    browser_env.assert_close(
        manager_box["y"] + manager_box["height"],
        sidebar_box["y"] + sidebar_box["height"] - 14,
        1,
        label="功能页主卡底部偏移",
    )
    assert detail_panel.evaluate("element => getComputedStyle(element).overflowY") == "auto"
    assert detail_panel.evaluate("element => element.scrollHeight > element.clientHeight")


def test_frontend_connections_workspace_stacks_cleanly_on_narrow_desktop(live_app, browser):
    page = browser.new_page(viewport={"width": 920, "height": 1000})
    register_dashboard_user(page, live_app, "connectionsnarrow")
    page.locator("#mobile-menu-toggle").click()
    page.locator('[data-dashboard-view="connections"]').click()
    expect(page.locator("#dashboard-view-connections")).to_be_visible()
    browser_env.wait_for_layout_settled(page)

    list_box = page.locator(".connections-list-panel").bounding_box()
    detail_box = page.locator(".connections-detail-panel").bounding_box()
    assert list_box is not None and detail_box is not None
    assert detail_box["y"] >= list_box["y"] + list_box["height"]
    assert page.evaluate("document.documentElement.scrollWidth") <= 920


@pytest.mark.parametrize("width", [375, 390, 768])
def test_frontend_mobile_compact_controls_and_action_menu(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844})
    register_dashboard_user(page, live_app, f"compact{width}")
    page.locator("#mobile-add-toggle").click()
    browser_env.wait_for_layout_settled(page)

    expect(page.locator("#term-info")).to_be_hidden()
    form_box = page.locator("#add-todo-form").bounding_box()
    title_box = page.locator("#new-todo-input").bounding_box()
    date_box = page.locator("#new-todo-due").bounding_box()
    add_box = page.locator("#add-todo-form button").bounding_box()
    assert form_box is not None
    assert title_box is not None
    assert date_box is not None
    assert add_box is not None
    assert date_box["y"] > title_box["y"]
    assert add_box["y"] > title_box["y"]
    assert title_box["width"] >= 200
    assert page.evaluate("document.documentElement.scrollWidth") <= width

    items = page.locator(".todo-row")
    expect(items).to_have_count(1)
    first_item = items.nth(0)
    first_trigger = first_item.locator(".mobile-action-trigger")
    first_trigger.scroll_into_view_if_needed()
    expect(first_trigger).to_be_visible()
    expect(first_trigger).to_have_attribute("aria-expanded", "false")
    expect(first_item.locator(".item-mobile-actions")).to_be_hidden()
    expect(first_item.locator(".item-desktop-actions")).to_be_hidden()

    first_trigger.scroll_into_view_if_needed()
    first_trigger.click()
    expect(first_trigger).to_have_attribute("aria-expanded", "true")
    expect(first_item.locator(".item-mobile-actions")).to_be_visible()
    expect(first_item.locator(".item-mobile-actions .btn-flag")).to_be_visible()
    expect(first_item.locator(".todo-check-slot .btn-dismiss")).to_be_visible()
    expect(first_item.locator(".item-mobile-actions .btn-delete")).to_be_visible()

    first_trigger.scroll_into_view_if_needed()
    first_trigger.click()
    expect(first_trigger).to_have_attribute("aria-expanded", "false")
    expect(first_item.locator(".item-mobile-actions")).to_be_hidden()

    page.fill("#new-todo-input", "Second compact mobile todo")
    page.click("#add-todo-form button")
    expect(page.locator(".todo-row").filter(has_text="Second compact mobile todo")).to_be_visible()
    expect(items).to_have_count(2)
    first_item = items.nth(0)
    second_item = items.nth(1)
    first_trigger = first_item.locator(".mobile-action-trigger")
    second_trigger = second_item.locator(".mobile-action-trigger")

    first_trigger.click()
    expect(first_item.locator(".item-mobile-actions")).to_be_visible()
    second_trigger.click()
    expect(first_item.locator(".item-mobile-actions")).to_be_hidden()
    expect(second_item.locator(".item-mobile-actions")).to_be_visible()


@pytest.mark.parametrize("width", [769, 1024])
def test_frontend_desktop_keeps_inline_todo_actions(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 844})
    register_dashboard_user(page, live_app, f"desktopactions{width}")

    todo = page.locator(".todo-row")
    expect(todo.locator(".item-desktop-actions")).to_be_visible()
    expect(todo.locator(".mobile-action-trigger")).to_be_hidden()
    expect(todo.locator(".item-mobile-actions")).to_be_hidden()


def test_frontend_custom_todos_subtasks_platform_cards_without_ocr(live_app, browser):
    page = browser.new_page()
    register_dashboard_user(page, live_app, "alice")

    expect(page.locator("#card-status-canvas")).to_have_class(re.compile(r"\bconnected\b"))
    expect(page.locator("#card-status-haoke")).to_have_class(re.compile(r"\bconnected\b"))
    expect(page.locator("#card-status-zhixuemeng")).to_have_class(re.compile(r"\bconnected\b"))
    expect(page.locator("#card-status-zhihuishu")).to_have_class(re.compile(r"\bconnected\b"))

    page.fill("#new-todo-input", "Frontend task #lab #urgent")
    page.click("#add-todo-form button")
    custom_item = page.locator(".todo-row-wrap").filter(has_text="Frontend task")
    expect(custom_item).to_be_visible()
    expect(custom_item.locator(".item-source-badge")).to_have_text("lab")
    # 设计稿：首个标签并入副标题元信息行（替代旧 label-badge 列）
    expect(custom_item.locator(".biz-todo__meta")).to_contain_text("lab")
    expect(custom_item.locator(".subtask-toggle")).to_have_text("\u25b8")

    custom_item.locator(".subtask-toggle").click()
    expect(custom_item.locator(".subtask-toggle")).to_have_text("\u25be")
    page.fill(".subtask-add-input", "Read chapter")
    page.press(".subtask-add-input", "Enter")
    expect(custom_item.locator(".subtask-text")).to_have_text("Read chapter")
    page.evaluate("window.customToday = '2026-07-09'")
    custom_item.locator(".subtask-due-input").fill("2026-07-09")
    custom_item.locator(".subtask-toggle").click()
    expect(custom_item.locator(".subtask-toggle")).to_contain_text("\u25b8")
    expect(custom_item.locator(".subtask-toggle .subtask-count-pill")).to_have_text("0/1")
    expect(custom_item.locator(".subtask-upcoming-preview")).to_have_count(0)

    expect(page.locator(".ocr-trigger-arrow-btn")).to_have_count(0)
    expect(page.locator("#ocr-text-input")).to_have_count(0)


def test_frontend_v2_preserves_core_todo_actions(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "coreactionsv2")

    canvas_item = page.locator(".todo-row").filter(has_text="Canvas seeded")
    expect(canvas_item).to_be_visible()
    canvas_item.locator(".item-desktop-actions .btn-flag").click()
    expect(canvas_item).to_have_class(re.compile(r"\bmanual-flagged\b"))
    canvas_item.locator(".todo-check-slot .btn-dismiss").click()
    expect(canvas_item).to_have_class(re.compile(r"\bdismissed\b"))
    expect(page.locator("#stat-pending-count")).to_have_text("0")
    completed_group = page.locator('.todo-group[data-group-key="completed"]')
    if completed_group.locator(".todo-group-heading").get_attribute("aria-expanded") == "false":
        completed_group.locator(".todo-group-heading").click()
    canvas_item.locator(".item-desktop-actions .btn-delete").click()
    expect(canvas_item).to_have_count(0)

    page.fill("#new-todo-input", "Original custom todo #lab")
    page.click("#add-todo-form button")
    custom_item = page.locator(".todo-row-wrap").filter(has_text="Original custom todo")
    expect(custom_item).to_be_visible()
    custom_item.locator(".editable-title").click()
    page.locator(".inline-edit-input").fill("Edited custom todo #updated")
    page.locator(".inline-edit-input").blur()

    custom_item = page.locator(".todo-row-wrap").filter(has_text="Edited custom todo")
    expect(custom_item.locator(".biz-todo__meta")).to_contain_text("updated")
    custom_item.locator(".subtask-toggle").click()
    custom_item.locator(".subtask-add-input").fill("Preserved subtask")
    page.evaluate("renderUnifiedList()")
    expect(custom_item.locator(".subtask-add-input")).to_have_value("Preserved subtask")
    custom_item.locator(".subtask-add-input").press("Enter")
    expect(custom_item.locator(".subtask-text")).to_have_text("Preserved subtask")

    custom_item.locator(".todo-check-slot .btn-dismiss").click()
    expect(custom_item.locator(".todo-row")).to_have_class(re.compile(r"\bdismissed\b"))
    if completed_group.locator(".todo-group-heading").get_attribute("aria-expanded") == "false":
        completed_group.locator(".todo-group-heading").click()
    custom_item.locator(".todo-check-slot .btn-dismiss").click()
    expect(custom_item.locator(".todo-row")).not_to_have_class(re.compile(r"\bdismissed\b"))
    custom_item.locator(".item-desktop-actions .btn-delete").click()
    confirm_dialog = page.locator("#ui-confirm-dialog")
    expect(confirm_dialog).to_be_visible()
    accept_btn = confirm_dialog.locator("[data-ui-confirm-accept]")
    expect(accept_btn).to_have_text("永久删除")
    accept_btn.click()
    expect(confirm_dialog).not_to_be_visible()
    expect(custom_item).to_have_count(0)


def test_frontend_external_platform_subtasks_lifecycle_and_badge(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "externalsubtaskuser")

    item = page.locator(".todo-row-wrap").filter(has_text="Canvas seeded")
    expect(item).to_be_visible()

    # Verify Scheme 3 micro-badge is present in the title
    source_badge = item.locator(".ui-source-tag--canvas")
    expect(source_badge).to_be_visible()
    expect(source_badge).to_have_text("Canvas")

    # Toggle subtasks
    toggle = item.locator(".subtask-toggle")
    expect(toggle).to_be_visible()
    expect(toggle).to_have_text("\u25b8")
    toggle.click()
    expect(toggle).to_have_text("\u25be")

    # Add a subtask
    item.locator(".subtask-add-input").fill("Canvas subtask step 1")
    item.locator(".subtask-add-input").press("Enter")
    expect(item.locator(".subtask-text")).to_have_text("Canvas subtask step 1")

    # Check the subtask checkbox
    checkbox = item.locator(".todo-subtask-row input[type='checkbox']")
    expect(checkbox).not_to_be_checked()
    checkbox.check()
    expect(checkbox).to_be_checked()

    # Reload and verify persistence
    page.reload()
    restored = page.locator(".todo-row-wrap").filter(has_text="Canvas seeded")
    expect(restored).to_be_visible()
    restored_toggle = restored.locator(".subtask-toggle")
    expect(restored_toggle).to_contain_text("\u25b8")
    expect(restored_toggle.locator(".subtask-count-pill")).to_have_text("1/1")
    restored_toggle.click()
    expect(restored.locator(".subtask-text")).to_have_text("Canvas subtask step 1")
    expect(restored.locator(".todo-subtask-row input[type='checkbox']")).to_be_checked()

    # Delete subtask
    restored.locator(".subtask-delete").click()
    expect(restored.locator(".subtask-text")).to_have_count(0)


def test_account_deletion_confirmation_panel_has_clear_inputs_and_guard(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "deletepanel")
    page.locator('[data-dashboard-view="settings"]').click()

    panel = page.locator(".account-delete-form")
    disclosure = page.locator("#settings-danger-disclosure")
    expect(disclosure).not_to_have_attribute("open", "")
    expect(panel).to_be_hidden()
    disclosure.locator("summary").click()
    expect(disclosure).to_have_attribute("open", "")
    expect(panel).to_be_visible()
    expect(panel.locator("input")).to_have_count(2)
    expect(panel.locator("input[type='password']")).to_be_visible()
    expect(page.locator("#account-delete-confirmation")).to_have_attribute("placeholder", "永久删除")
    button = page.locator(".settings-danger-button")
    expect(button).to_be_disabled()
    page.fill("#account-delete-password", "a-password")
    page.fill("#account-delete-confirmation", "永久删除")
    expect(button).to_be_enabled()


def test_account_deletion_confirmation_panel_stacks_on_mobile(live_app, browser):
    page = browser.new_page(viewport={"width": 390, "height": 844})
    register_dashboard_user(page, live_app, "deletepanelmobile")
    page.locator("#mobile-menu-toggle").click()
    page.locator('[data-dashboard-view="settings"]').click()

    password = page.locator("#account-delete-password")
    confirmation = page.locator("#account-delete-confirmation")
    expect(password).to_be_hidden()
    page.locator("#settings-danger-disclosure summary").click()
    expect(password).to_be_visible()
    expect(confirmation).to_be_visible()
    browser_env.wait_for_layout_settled(page)
    password_box = password.bounding_box()
    confirmation_box = confirmation.bounding_box()
    assert password_box is not None and confirmation_box is not None
    assert confirmation_box["y"] > password_box["y"] + password_box["height"]
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_frontend_agent_v2_preferences_and_cutover_status(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "agentv2user")
    page.locator('[data-dashboard-view="agent"]').click()
    expect(page.locator("#dashboard-view-agent").get_by_role("heading", name="Agent 接入")).to_be_visible()
    expect(page.locator("#agent-token-plaintext-card")).to_be_hidden()
    expect(page.locator("#agent-onboarded-badge")).to_have_text("等待沟通")
    expect(page.locator("#agent-guide-heading")).to_be_visible()

    # Right column holds personal agreements & created AI links to the right of left column on desktop
    primary_box = page.locator(".agent-primary-col").bounding_box()
    secondary_box = page.locator(".agent-secondary-col").bounding_box()
    assert primary_box is not None and secondary_box is not None
    assert secondary_box["x"] > primary_box["x"]

    # Connection name starts empty and all three permission options stay visible and unselected until user chooses
    name_input = page.locator("#agent-token-name-input")
    read_radio = page.locator("#agent-mode-read")
    academic_radio = page.locator("#agent-mode-academic-collaborate")
    full_radio = page.locator("#agent-mode-full-collaborate")
    expect(name_input).to_be_visible()
    expect(name_input).to_have_value("")
    expect(read_radio).to_be_visible()
    expect(academic_radio).to_be_visible()
    expect(full_radio).to_be_visible()
    expect(read_radio).not_to_be_checked()
    expect(academic_radio).not_to_be_checked()
    expect(full_radio).not_to_be_checked()
    expect(page.locator("#agent-token-mode-select")).to_have_count(0)
    expect(page.locator("#dashboard-view-agent")).not_to_contain_text("Muse")

    # Submitting without choosing a permission triggers explicit inline error without creating a token
    page.locator("#agent-token-create").click()
    expect(page.locator("#agent-mode-error")).to_be_visible()
    expect(page.locator("#agent-token-plaintext-card")).to_be_hidden()

    page.locator("#agent-include-personal").check()
    expect(page.locator("#agent-preferences-feedback")).to_contain_text("已开启")
    name_input.fill("主力电脑")
    academic_radio.check()
    expect(page.locator("#agent-mode-error")).to_be_hidden()

    page.locator("#agent-token-create").click()
    expect(page.locator("#agent-token-plaintext-card")).to_be_visible()
    # Prompt details automatically open once generated & copied
    expect(page.locator("#agent-connect-details")).to_have_attribute("open", "")
    expect(page.locator("#agent-connect-card-preview")).to_be_visible()
    expect(page.locator("#agent-connect-card-preview")).to_have_value(re.compile(r"/api/agent/v2/guide"))
    expect(page.locator("#agent-token-copy-secret")).to_be_visible()
    expect(page.locator("#agent-url-copy")).to_be_visible()
    expect(page.locator("#agent-tokens-list")).to_contain_text("主力电脑")
    expect(page.locator("#agent-tokens-list")).to_contain_text("学业轻协作")
    expect(page.locator("#agent-tokens-list")).to_contain_text("等待发给 AI")

    token = page.locator("#agent-token-input").input_value()
    assert token.startswith("cda_")

    # Secret copy button copies / triggers toast feedback cleanly
    page.locator("#agent-token-copy-secret").click()
    expect(page.locator("body")).to_contain_text("复制")

    # Simulate client completing conversational onboarding and backing up preferences to cloud (legacy low normalized out)
    saved = page.request.post(
        live_app + "/api/agent/v2/tools/save_preferences",
        headers={"Authorization": f"Bearer {token}"},
        data={
            "reminder_minutes": 1440,
            "poll_interval_minutes": 15,
            "notify_channels": "主聊推送",
            "course_priorities": {"电路理论": "high", "体育": "low"},
            "habit": "周末集中写实验报告",
        },
    )
    assert saved.ok

    page.reload()
    page.locator('[data-dashboard-view="agent"]').click()
    expect(page.locator("#agent-tokens-list")).to_contain_text("已连接")
    expect(page.locator("#agent-token-plaintext-card")).to_be_hidden()
    expect(page.locator("#agent-onboarded-badge")).to_have_text("已同步")
    expect(page.locator("#agent-synced-prefs-body")).to_contain_text("每 15 分钟看一眼")
    expect(page.locator("#agent-synced-prefs-body")).to_contain_text("主聊推送")
    expect(page.locator("#agent-synced-prefs-body")).to_contain_text("电路理论")
    expect(page.locator("#agent-synced-prefs-body")).not_to_contain_text("少打扰")
    expect(page.locator("#agent-synced-prefs-body")).not_to_contain_text("水课")

    page.locator("#agent-prefs-reset").click()
    expect(page.locator("#agent-onboarded-badge")).to_have_text("等待沟通")
    expect(page.locator("#agent-include-personal")).to_be_checked()
    page.close()


def test_frontend_agent_v2_cancel_pending_token(live_app, browser):
    page = browser.new_page(viewport={"width": 390, "height": 900})
    register_dashboard_user(page, live_app, "agentrrotate")
    page.evaluate("switchDashboardView('agent')")
    page.locator("#agent-mode-read").check()
    page.locator("#agent-token-create").click()
    expect(page.locator("#agent-token-plaintext-card")).to_be_visible()
    expect(page.locator("#agent-connect-details")).to_have_attribute("open", "")
    token = page.locator("#agent-token-input").input_value()
    assert token.startswith("cda_")
    page.locator("#agent-tokens-list").get_by_role("button", name="断开").click()
    expect(page.locator("#agent-token-plaintext-card")).to_be_hidden()
    expect(page.locator("#agent-tokens-list")).to_contain_text("还没有已创建的 AI 链接")
    response = page.request.post(live_app + "/api/agent/v2/tools/get_overview",
                                 headers={"Authorization": f"Bearer {token}"}, data={})
    assert response.status == 401
    assert page.evaluate('document.documentElement.scrollWidth') <= 390
    page.close()


def test_csrf_wrapper_preserves_request_method_headers_and_only_injects_same_origin(live_app, browser):
    from pathlib import Path
    page = browser.new_page()
    register_dashboard_user(page, live_app, 'csrfrequestuser')
    source = (Path(__file__).parents[1] / 'frontend/assets/js/csrf.js').read_text(encoding='utf-8')
    page.evaluate('''() => {
      window.csrfCalls = [];
      window.fetch = async (input, init) => {
        const request = new Request(input, init);
        window.csrfCalls.push({method: request.method, headers: Object.fromEntries(request.headers)});
        return new Response('{}', {headers: {'Content-Type': 'application/json'}});
      };
    }''')
    page.evaluate(source)
    calls = page.evaluate('''async () => {
      await fetch(new Request(location.origin + '/api/probe', {method:'POST', headers:{'X-Original':'kept'}}), {headers:{'X-Extra':'kept too'}});
      await fetch(new Request('https://example.invalid/probe', {method:'DELETE', headers:{'X-Original':'kept'}}));
      await fetch(new Request(location.origin + '/api/probe', {method:'GET'}));
      return window.csrfCalls;
    }''')
    assert calls[0]['method'] == 'POST'
    assert calls[0]['headers']['x-original'] == 'kept'
    assert calls[0]['headers']['x-extra'] == 'kept too'
    assert calls[0]['headers']['x-csrf-token']
    assert 'x-csrf-token' not in calls[1]['headers']
    assert 'x-csrf-token' not in calls[2]['headers']


def test_request_timeout_covers_body_and_external_cancel_is_distinct(live_app, browser):
    page = browser.new_page()
    register_dashboard_user(page, live_app, 'requestbudgetuser')
    result = page.evaluate('''async () => {
      window.fetch = async (_url, options) => ({ok: true, json: () => new Promise((resolve, reject) => {
        options.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), {once:true});
      })});
      try { await dashboardApi.requestJson('/slow-body', {timeout:30}); }
      catch (error) { return {code:error.code, isTimeout:error.isTimeout}; }
    }''')
    assert result == {'code': 'timeout', 'isTimeout': True}
    cancelled = page.evaluate('''async () => {
      window.fetch = async (_url, options) => {
        if (options.signal.aborted) throw new DOMException('aborted', 'AbortError');
      };
      const controller = new AbortController(); controller.abort();
      try { await dashboardApi.requestJson('/cancel', {signal:controller.signal}); }
      catch (error) { return {code:error.code, isTimeout:error.isTimeout}; }
    }''')
    assert cancelled == {'code': 'cancelled', 'isTimeout': False}


def test_frontend_todo_completion_sinks_and_syncs_with_agenda(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "agendasink")

    today_str = page.evaluate("workspaceTodayISO()")
    page.fill("#new-todo-input", "今日必做测试")
    page.fill("#new-todo-due", today_str)
    page.click("#add-todo-form button")

    today_group = page.locator(".todo-group").filter(has_text="今天")
    expect(today_group).to_be_visible()
    expect(today_group.locator(".todo-row").filter(has_text="今日必做测试")).to_be_visible()

    expect(page.locator('#today-schedule-content .period-event').filter(has_text='今日必做测试')).to_have_count(0)
    agenda_url = f'{live_app}/api/agenda?start={today_str}&end={today_str}'
    day = page.request.get(agenda_url).json()['days'][0]
    assert next(item for item in day['deadlines'] if item['title'] == '今日必做测试')['done'] is False

    todo_row = page.locator(".todo-row").filter(has_text="今日必做测试")
    todo_row.locator(".todo-check-slot .btn-dismiss").click()

    completed_group = page.locator(".todo-group.is-completed")
    expect(completed_group).to_be_visible()
    expect(completed_group.locator(".ui-card__title")).to_have_text("已完成")
    expect(completed_group).to_have_class(re.compile(r"\bis-collapsed\b"))
    completed_group.locator(".todo-group-heading").click()
    expect(completed_group.locator(".todo-row").filter(has_text="今日必做测试")).to_be_visible()
    expect(page.locator(".todo-group-heading .ui-card__title").filter(has_text=re.compile(r"^今天$"))).to_have_count(0)

    day = page.request.get(agenda_url).json()['days'][0]
    assert next(item for item in day['deadlines'] if item['title'] == '今日必做测试')['done'] is True
    expect(page.locator('#today-schedule-content .period-event').filter(has_text='今日必做测试')).to_have_count(0)

    # Test that courses past their end_time are marked is-done, while future courses are not
    course_classes = page.evaluate("""() => {
      const pastCourse = {kind: 'course', date: workspaceTodayISO(), start_time: '00:01', end_time: '00:02', title: '已结束课程'};
      const futureCourse = {kind: 'course', date: workspaceTodayISO(), start_time: '23:58', end_time: '23:59', title: '未开始课程'};
      const pastBtn = agendaEventButton(pastCourse);
      const futureBtn = agendaEventButton(futureCourse);
      return {
        pastDone: pastBtn.classList.contains('is-done'),
        futureDone: futureBtn.classList.contains('is-done')
      };
    }""")
    assert course_classes["pastDone"] is True
    assert course_classes["futureDone"] is False


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("theme", ["blue", "moss"])
def test_frontend_today_and_overdue_visual_consistency(live_app, browser, width, theme):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "visualconsistency")
    page.evaluate("switchDashboardView('settings')")
    page.locator(f'[data-appearance-theme="{theme}"]').click()
    page.evaluate("switchDashboardView('overview')")

    # 1. 验证 KPI 概览带有入场动效类 enter-kpis
    expect(page.locator("#dashboard-kpis")).to_have_class(re.compile(r"\benter-kpis\b"))

    today_str = page.evaluate("workspaceTodayISO()")
    # 2. 添加今天到期的自定义待办和逾期的自定义待办
    page.fill("#new-todo-input", "今日正常待办")
    page.fill("#new-todo-due", today_str)
    page.click("#add-todo-form button")
    today_row = page.locator(".todo-row").filter(has_text="今日正常待办")
    expect(today_row).to_be_visible()

    page.fill("#new-todo-input", "已逾期待办事项")
    page.fill("#new-todo-due", "2026-07-01")
    page.click("#add-todo-form button")
    overdue_row = page.locator(".todo-row").filter(has_text="已逾期待办事项")
    expect(overdue_row).to_be_visible()

    # 3. 验证仅逾期待办使用 danger 底色与左侧强调线，今日待办保持正常底色与蓝色胶囊
    expect(overdue_row).to_have_class(re.compile(r"\bui-list-item--danger\b"))
    expect(overdue_row).to_have_class(re.compile(r"\bis-overdue\b"))
    expect(today_row).not_to_have_class(re.compile(r"\bui-list-item--danger\b"))
    expect(today_row).not_to_have_class(re.compile(r"\bis-overdue\b"))
    expect(today_row).to_have_class(re.compile(r"\bis-today\b"))

    # 3b. 近三天只把截止标签标成黄色胶囊，行底色必须保持白底，不能是黄底警示行
    soon_str = (datetime.strptime(today_str, "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d")
    page.fill("#new-todo-input", "近三天的待办事项")
    page.fill("#new-todo-due", soon_str)
    page.click("#add-todo-form button")
    soon_row = page.locator(".todo-row").filter(has_text="近三天的待办事项")
    expect(soon_row).to_be_visible()
    expect(soon_row).to_have_class(re.compile(r"\bis-approaching\b"))
    expect(soon_row).not_to_have_class(re.compile(r"\bui-list-item--warning\b"))
    expect(soon_row).not_to_have_class(re.compile(r"\bui-list-item--danger\b"))
    soon_due = soon_row.locator(".item-due")
    expect(soon_due).to_have_css("color", "rgb(176, 114, 8)")
    expect(soon_due).to_have_css("background-color", "rgb(253, 246, 231)")
    expect(soon_due).to_have_css("border-radius", "999px")
    # 今日同样保留胶囊底色，只有字色与底色变红；行本身不铺色。
    today_due = today_row.locator(".item-due")
    expect(today_due).to_have_css("color", "rgb(214, 69, 69)")
    expect(today_due).to_have_css("background-color", "rgb(253, 240, 240)")
    expect(today_due).to_have_css("border-radius", "999px")

    # 4. 创建一个计划在今天推进的项目任务，验证其日期胶囊为纯净日期文本且无计划汉字前缀
    page.evaluate("""async (todayStr) => {
        const csrf = window.CSRF_TOKEN || '';
        const projRes = await fetch('/api/projects', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
            body: JSON.stringify({name: '视觉一致性项目'})
        });
        const proj = (await projRes.json()).project;
        await fetch(`/api/projects/${proj.id}/tasks`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
            body: JSON.stringify({
                name: '今日项目行动',
                due_date: todayStr,
                commitment: 'growth'
            })
        });
    }""", today_str)
    page.reload()

    project_row = page.locator(".todo-row").filter(has_text="今日项目行动")
    expect(project_row).to_be_visible()
    expect(project_row).not_to_have_class(re.compile(r"\bui-list-item--danger\b"))
    expect(project_row).to_have_class(re.compile(r"\bis-today\b"))

    # 验证胶囊文字为纯净日期（today_str），不含“计划 ”前缀
    due_badge = project_row.locator(".project-due-editable .todo-date-desktop")
    expect(due_badge).to_have_text(today_str)
    expect(due_badge).not_to_contain_text("计划")

    # 同一天的自定义与项目日期使用相同的胶囊尺寸和文字排版。
    expect(page.locator(".todo-row.is-today .editable-due")).to_be_visible()
    expect(page.locator(".todo-row.is-today .project-due-editable")).to_be_visible()
    date_styles = page.evaluate("""() => [
        document.querySelector('.todo-row.is-today .editable-due'),
        document.querySelector('.todo-row.is-today .project-due-editable')
    ].map(el => {
        const rect = el.getBoundingClientRect();
        const css = getComputedStyle(el);
        return {width: rect.width, height: rect.height, font: css.fontFamily,
                size: css.fontSize, lineHeight: css.lineHeight,
                letterSpacing: css.letterSpacing, padding: css.padding};
    })""")
    assert date_styles[0] == date_styles[1]

    # 5. 验证非自定义待办占位符没有实心黑三角符号
    expect(project_row.locator(".subtask-toggle-placeholder")).not_to_contain_text("\u25b8")


def test_frontend_recurring_todo_creation_and_homepage_single_item(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    register_dashboard_user(page, live_app, "recurringuser")

    today_str = page.evaluate("workspaceTodayISO()")

    # 1. 提交新建每周重复待办
    page.fill("#new-todo-input", "每周电工实验")
    page.fill("#new-todo-due", today_str)
    page.select_option("#new-todo-repeat", "weekly")
    page.click("#add-todo-form button")

    # 2. 验证首页展示该重复待办，且仅有 1 项该系列的条目
    rec_row = page.locator(".todo-row").filter(has_text="每周电工实验")
    expect(rec_row).to_be_visible()
    expect(rec_row).to_contain_text("↻ 重复待办 · 每周")
    expect(rec_row).to_have_count(1)

    # 3. 验证点击标题打开事项详情弹窗
    title_btn = rec_row.locator(".action-title-button")
    title_btn.click()
    dialog = page.locator("#action-detail-dialog")
    expect(dialog).to_be_visible()
    expect(page.locator("#action-detail-title")).to_have_text("每周电工实验")

    # 关闭弹窗
    page.locator('#action-detail-dialog button[aria-label="关闭事项详情"]').click()
    expect(dialog).not_to_be_visible()

    # 4. 点击完成按钮完成本次
    rec_row.locator(".todo-check-slot .btn-dismiss").click()

    next_rec_row = page.locator(".todo-row:not(.dismissed)").filter(has_text="每周电工实验")
    expect(next_rec_row).to_have_count(1)
    completed = page.locator('[data-group-key="completed"]')
    finished_occurrence = completed.locator(".todo-row").filter(has_text="每周电工实验")
    expect(finished_occurrence).to_have_count(1)
    skip_btn = next_rec_row.locator(".item-desktop-actions .btn-action-skip")
    expect(skip_btn).to_be_visible()
    expect(skip_btn.locator("svg.todo-action-icon")).to_have_count(1)

    # 5. 验证普通待办与重复待办的操作按钮在桌面端逐列垂直对齐
    page.fill("#new-todo-input", "普通对齐校验待办")
    page.fill("#new-todo-due", today_str)
    page.select_option("#new-todo-repeat", "none")
    page.click("#add-todo-form button")
    normal_row = page.locator(".todo-row").filter(has_text="普通对齐校验待办")
    expect(normal_row).to_be_visible()
    browser_env.wait_for_layout_settled(page)

    normal_cols = normal_row.evaluate("""row => {
        const xOf = sel => row.querySelector(sel).getBoundingClientRect().x;
        return {
            dismiss: xOf('.todo-check-slot .btn-dismiss'),
            secondary: xOf('.item-desktop-actions .btn-flag'),
            detail: xOf('.item-desktop-actions .btn-detail'),
            delete: xOf('.item-desktop-actions .btn-delete'),
        };
    }""")
    recurring_cols = next_rec_row.evaluate("""row => {
        const xOf = sel => row.querySelector(sel).getBoundingClientRect().x;
        return {
            dismiss: xOf('.todo-check-slot .btn-dismiss'),
            secondary: xOf('.item-desktop-actions .btn-action-skip'),
            detail: xOf('.item-desktop-actions .btn-detail'),
            delete: xOf('.item-desktop-actions .btn-delete'),
        };
    }""")
    for slot in ("dismiss", "secondary", "detail", "delete"):
        browser_env.assert_close(normal_cols[slot], recurring_cols[slot], 1, label=f"待办操作列对齐:{slot}")

    completed.locator(".todo-group-heading").click()
    finished_occurrence.get_by_role("button", name="取消完成", exact=True).click()
    expect(finished_occurrence).to_have_count(0)


def test_frontend_connections_status_badges_distinguish_connected_and_disconnected_in_light_mode(live_app, browser):
    from storage import write_json_file
    from user_paths import user_dir

    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    username = "connstatuslight"
    register_dashboard_user(page, live_app, username)
    # The shared fixture mocks the overview reader. The config endpoint checks
    # the actual file, so exercise both missing and present cache states.
    assert page.request.get(f"{live_app}/api/config").json()["sync"]["error_code"] == "cache_missing"
    write_json_file(user_dir(username) / "canvas_cache.json", dashboard_app.get_canvas_cached_todos(username)["data"])
    with page.expect_response("**/api/config") as config:
        page.locator('[data-dashboard-view="connections"]').click()
    assert config.value.json()["sync"]["is_confirmed"]
    expect(page.locator("#dashboard-view-connections")).to_be_visible()

    connected_badge = page.locator("#card-status-canvas")
    disconnected_badge = page.locator("#card-status-ketangpai")
    expect(connected_badge).to_have_text("已连接")
    expect(disconnected_badge).to_have_text("未连接")

    styles = page.evaluate("""() => {
        const read = el => {
            const cs = getComputedStyle(el);
            const dot = getComputedStyle(el, '::before');
            return {
                color: cs.color,
                backgroundColor: cs.backgroundColor,
                borderColor: cs.borderColor,
                dotBg: dot.backgroundColor,
            };
        };
        return {
            connected: read(document.getElementById('card-status-canvas')),
            disconnected: read(document.getElementById('card-status-ketangpai')),
        };
    }""")
    assert styles["connected"]["color"] != styles["disconnected"]["color"]
    assert styles["connected"]["backgroundColor"] != styles["disconnected"]["backgroundColor"]
    assert styles["connected"]["borderColor"] != styles["disconnected"]["borderColor"]
    assert styles["connected"]["dotBg"] != styles["disconnected"]["dotBg"]
    page.close()


@pytest.mark.parametrize("width", [769, 961, 1280, 1440, 1920])
@pytest.mark.parametrize("theme", ["blue", "moss"])
def test_desktop_refinement_keeps_colored_tags_and_readable_rows(live_app, browser, width, theme):
    page = browser.new_page(viewport={"width": width, "height": 900}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, f"polish{width}{theme}")
    title = "核对自动控制原理实验报告的参数、图表与结论，并整理下一次讨论的问题"
    response = page.request.post(f"{live_app}/api/custom/todos", data={"text": title, "due_date": None},
                                 headers={"X-CSRF-Token": page.evaluate("window.CSRF_TOKEN")})
    assert response.ok
    page.reload()
    page.evaluate("switchDashboardView('settings')")
    page.locator(f'[data-appearance-theme="{theme}"]').click()
    page.evaluate("switchDashboardView('overview')")
    row = page.locator('.todo-row', has_text=title)
    expect(row).to_be_visible()
    # The initial platform refresh can detach a row between locator resolution
    # and measurement, so read the layout only once it is final.
    browser_env.wait_for_layout_settled(page)
    expect(row.locator('.ui-source-tag--custom')).to_be_visible()
    expect(row.locator('.item-source-badge')).to_be_hidden()
    expect(page.locator('#stat-pending-diff')).to_contain_text('今日 0 项 · 已完成 0 项')
    assert row.locator('.item-title').evaluate('e => getComputedStyle(e).fontSize') == '13.5px'
    assert row.locator('.ui-source-tag--custom').evaluate('e => getComputedStyle(e).backgroundColor') != 'rgba(0, 0, 0, 0)'
    if width >= 1280:
        # 105px / 76px 是设计稿对各卡片的高度上限；KPI 数值同行取
        # max-min <= 1 仅容纳亚像素取整。
        assert page.locator('.context-card').bounding_box()['height'] <= 105
        for card in page.locator('.kpi').all():
            assert card.bounding_box()['height'] <= 76
        positions = page.locator('.k-value').evaluate_all('nodes => nodes.map(e => e.getBoundingClientRect().top)')
        assert max(positions) - min(positions) <= 1
    row.locator('.editable-due').click()
    expect(row.locator('.inline-edit-date-input')).to_have_value('')
    row.locator('.inline-edit-date-input').press('Escape')
    page.close()


def test_frontend_connection_status_contrast_and_todo_action_column_alignment(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, "statusalign")

    today_str = page.evaluate("workspaceTodayISO()")
    page.fill("#new-todo-input", "普通自定义对齐测试")
    page.fill("#new-todo-due", today_str)
    page.click("#add-todo-form button")
    expect(page.locator(".todo-row", has_text="普通自定义对齐测试")).to_be_visible()

    page.fill("#new-todo-input", "每周重复对齐测试")
    page.fill("#new-todo-due", today_str)
    page.select_option("#new-todo-repeat", "weekly")
    page.click("#add-todo-form button")
    rec_row = page.locator(".todo-row", has_text="每周重复对齐测试")
    expect(rec_row).to_be_visible()
    browser_env.wait_for_layout_settled(page)

    # 跳过按钮使用矢量图标，避免原始 emoji 样式
    skip_btn = rec_row.locator(".item-desktop-actions .btn-action-skip")
    expect(skip_btn.locator("svg.todo-action-icon")).to_have_count(1)
    assert "⏭" not in (skip_btn.text_content() or "")

    # 普通待办与重复待办的桌面操作按钮应逐列对齐
    alignment = page.evaluate("""() => {
        const normal = [...document.querySelectorAll('.todo-row')].find(r => r.textContent.includes('普通自定义对齐测试'));
        const rec = [...document.querySelectorAll('.todo-row')].find(r => r.textContent.includes('每周重复对齐测试'));
        const xOf = (row, sel) => row?.querySelector(sel)?.getBoundingClientRect().x;
        return {
            normal: {
                dismiss: xOf(normal, '.todo-check-slot .btn-dismiss'),
                secondary: xOf(normal, '.item-desktop-actions .btn-flag'),
                detail: xOf(normal, '.item-desktop-actions .btn-detail'),
                del: xOf(normal, '.item-desktop-actions .btn-delete'),
            },
            rec: {
                dismiss: xOf(rec, '.todo-check-slot .btn-dismiss'),
                secondary: xOf(rec, '.item-desktop-actions .btn-action-skip'),
                detail: xOf(rec, '.item-desktop-actions .btn-detail'),
                del: xOf(rec, '.item-desktop-actions .btn-delete'),
            },
        };
    }""")
    for col in ("dismiss", "secondary", "detail", "del"):
        assert alignment["normal"][col] is not None and alignment["rec"][col] is not None
        browser_env.assert_close(alignment["normal"][col], alignment["rec"][col], 1, label=f"待办操作列 {col}")

    # 浅色模式下「已连接」与「未连接」在底色、字色和圆点填充上都明显区分
    page.locator('[data-dashboard-view="connections"]').click()
    expect(page.locator("#dashboard-view-connections")).to_be_visible()
    browser_env.wait_for_layout_settled(page)
    connected = page.locator("#login-cards .connection-platform-status.ui-status--success").first
    disconnected = page.locator("#login-cards .connection-platform-status.ui-status--neutral").first
    expect(connected).to_be_visible()
    expect(disconnected).to_be_visible()
    styles = page.evaluate("""() => {
        const read = el => {
            const s = getComputedStyle(el);
            const dot = getComputedStyle(el, '::before');
            return {
                bg: s.backgroundColor,
                color: s.color,
                borderColor: s.borderColor,
                dotBg: dot.backgroundColor,
                dotBorderWidth: dot.borderTopWidth,
            };
        };
        return {
            connected: read(document.querySelector('#login-cards .connection-platform-status.ui-status--success')),
            disconnected: read(document.querySelector('#login-cards .connection-platform-status.ui-status--neutral')),
        };
    }""")
    assert styles["connected"]["bg"] != styles["disconnected"]["bg"]
    assert styles["connected"]["color"] != styles["disconnected"]["color"]
    assert styles["connected"]["dotBg"] != styles["disconnected"]["dotBg"]
    assert styles["disconnected"]["dotBorderWidth"] != "0px"
    page.close()


def test_frontend_shared_contract_tags_tracks_tomorrow_deferred_and_agent_tiers(live_app, browser):
    """Verify all 5 frontend UI contracts against the shared API contract."""
    page = browser.new_page(viewport={"width": 1440, "height": 960}, reduced_motion="reduce")
    register_dashboard_user(page, live_app, "contractui")
    today_str = page.evaluate("workspaceTodayISO()")
    tomorrow_str = page.evaluate("workspaceTomorrowISO()")

    state = {
        "tags": [{"id": 1, "name": "科研", "color": "emerald"}],
        "next_tag_id": 2,
        "tracks": [
            {
                "id": 10,
                "name": "毕设主线",
                "objective": "完成系统设计与验收",
                "due_date": "2026-09-01",
                "status": "active",
                "stale_days": 14,
                "completed_count": 1,
                "pending_count": 1,
                "total_count": 2,
                "tasks": [
                    {"id": 101, "title": "搭建实验环境", "done": False, "track_id": 10, "track_order": 0, "ref": "custom:101"},
                    {"id": 103, "title": "确定课题方向", "done": True, "track_id": 10, "track_order": 1, "ref": "custom:103"},
                ],
            }
        ],
        "todos": [
            {
                "id": 101,
                "text": "搭建实验环境",
                "due_date": None,
                "highlighted": False,
                "done": False,
                "track_id": 10,
                "track_name": "毕设主线",
                "tracking_state": "active",
                "subtasks": [],
                "ref": "custom:101",
            },
            {
                "id": 201,
                "text": "阅读论文笔记",
                "due_date": today_str,
                "tag_id": 1,
                "tag_name": "科研",
                "tag_color": "emerald",
                "highlighted": False,
                "done": False,
                "tracking_state": "active",
                "subtasks": [],
                "ref": "custom:201",
            },
            {
                "id": 202,
                "text": "暂缓的设备采购",
                "due_date": None,
                "highlighted": False,
                "done": False,
                "tracking_state": "someday",
                "is_deferred": True,
                "subtasks": [],
                "ref": "custom:202",
            },
        ],
        "next_todo_id": 300,
        "tokens": [],
    }

    def json_reply(route, body, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    def handle_tags(route):
        req = route.request
        if req.method == "GET":
            json_reply(route, {"ok": True, "tags": state["tags"]})
        elif req.method == "POST":
            payload = req.post_data_json or {}
            tag = {"id": state["next_tag_id"], "name": payload["name"], "color": payload.get("color", "indigo")}
            state["next_tag_id"] += 1
            state["tags"].append(tag)
            json_reply(route, {"ok": True, "tag": tag})
        else:
            route.continue_()

    def handle_tracks_overview(route):
        active = [t for t in state["tracks"] if t["status"] == "active"]
        json_reply(route, {
            "ok": True,
            "active_track_count": len(active),
            "active_tracks": active,
            "paused_count": 0,
            "completed_count": 0,
        })

    def handle_tracks(route):
        req = route.request
        if req.method == "GET":
            json_reply(route, {"ok": True, "tracks": state["tracks"]})
        else:
            route.continue_()

    def handle_custom_todos(route):
        req = route.request
        if req.method == "GET":
            json_reply(route, {"ok": True, "today": today_str, "data": state["todos"]})
        elif req.method == "POST":
            payload = req.post_data_json or {}
            tid = state["next_todo_id"]
            state["next_todo_id"] += 1
            tag = next((t for t in state["tags"] if t["id"] == payload.get("tag_id")), None)
            track = next((tr for tr in state["tracks"] if tr["id"] == payload.get("track_id")), None)
            todo = {
                "id": tid,
                "text": payload["text"],
                "due_date": payload.get("due_date") or None,
                "tag_id": tag["id"] if tag else None,
                "tag_name": tag["name"] if tag else None,
                "tag_color": tag["color"] if tag else None,
                "track_id": track["id"] if track else None,
                "track_name": track["name"] if track else None,
                "highlighted": False,
                "done": False,
                "tracking_state": "active",
                "subtasks": [],
                "ref": f"custom:{tid}",
            }
            state["todos"].append(todo)
            if track:
                track["tasks"].append({"id": tid, "title": todo["text"], "done": False, "track_id": track["id"], "track_order": 9, "ref": todo["ref"]})
                track["next_tasks"] = [t for t in track["tasks"] if not t.get("done")][:2]
                track["pending_count"] += 1
                track["total_count"] += 1
            json_reply(route, {"ok": True, "todo": todo})
        else:
            route.continue_()

    def handle_action_item(route):
        req = route.request
        ref = unquote(req.url.split("/api/actions/")[-1].split("?")[0])
        todo = next((t for t in state["todos"] if t["ref"] == ref or f"custom:{t['id']}" == ref), None)
        if not todo:
            json_reply(route, {"ok": False, "error": "not found"}, status=404)
            return
        if req.method == "GET":
            json_reply(route, {
                "ok": True,
                "action": {
                    "ref": todo["ref"],
                    "source": "custom",
                    "id": todo["id"],
                    "title": todo["text"],
                    "details": "",
                    "due_date": todo["due_date"],
                    "tag_id": todo.get("tag_id"),
                    "tag_name": todo.get("tag_name"),
                    "track_id": todo.get("track_id"),
                    "track_name": todo.get("track_name"),
                    "tracking_state": todo.get("tracking_state", "active"),
                    "snooze_until": todo.get("snooze_until"),
                    "editable": True,
                    "done": todo["done"],
                },
            })
        elif req.method == "PUT":
            payload = req.post_data_json or {}
            if "tag_id" in payload:
                tag = next((t for t in state["tags"] if t["id"] == payload["tag_id"]), None)
                todo["tag_id"] = tag["id"] if tag else None
                todo["tag_name"] = tag["name"] if tag else None
                todo["tag_color"] = tag["color"] if tag else None
            if "track_id" in payload:
                track = next((tr for tr in state["tracks"] if tr["id"] == payload["track_id"]), None)
                todo["track_id"] = track["id"] if track else None
                todo["track_name"] = track["name"] if track else None
            if "tracking_state" in payload:
                todo["tracking_state"] = payload["tracking_state"]
                todo["snooze_until"] = payload.get("snooze_until")
                todo["is_deferred"] = todo["tracking_state"] in ("someday", "snoozed")
            json_reply(route, {"ok": True, "action": {"ref": todo["ref"]}})

    def handle_agenda(route):
        json_reply(route, {
            "ok": True,
            "start": today_str,
            "end": tomorrow_str,
            "days": [
                {"date": today_str, "timed": [{"kind": "course", "title": "自动控制原理", "start_time": "10:00", "end_time": "11:35", "location": "中法 C405"}], "deadlines": [], "planned": []},
                {"date": tomorrow_str, "timed": [{"kind": "one_off", "title": "明天实验准备", "start_time": "15:00", "end_time": "16:00", "location": "实验室"}], "deadlines": [], "planned": []},
            ],
        })

    def handle_agent_settings(route):
        json_reply(route, {
            "ok": True,
            "url": f"{live_app}/mcp",
            "guide_url": f"{live_app}/api/agent/v2/guide",
            "preferences": {"onboarded": False, "include_personal": False},
            "tokens": state["tokens"],
        })

    def handle_agent_token(route):
        payload = route.request.post_data_json or {}
        tok = {
            "id": "tok-1",
            "name": payload.get("name", "学习连接"),
            "mode": payload.get("mode", "read"),
            "tier": payload.get("mode", "read"),
            "created_at": "2026-07-25T10:00:00+08:00",
            "verified_at": None,
        }
        state["tokens"].append(tok)
        json_reply(route, {"ok": True, "token": "cda_mock_token", "connect_card": "connect", "url": f"{live_app}/mcp", "guide_url": f"{live_app}/api/agent/v2/guide"})

    page.route("**/api/tags", handle_tags)
    page.route("**/api/tracks/overview", handle_tracks_overview)
    page.route("**/api/tracks", handle_tracks)
    page.route("**/api/custom/todos", handle_custom_todos)
    page.route("**/api/actions/*", handle_action_item)
    page.route("**/api/agenda*", handle_agenda)
    page.route("**/api/agent/settings-v2", handle_agent_settings)
    page.route("**/api/agent/token-v2", handle_agent_token)

    page.evaluate("refreshWorkspaceSurfaces()")

    # 1. Custom tags pill & unified single-row tag chip filter
    tagged_row = page.locator(".todo-row", has_text="阅读论文笔记")
    expect(tagged_row.locator('.ui-source-tag--tagged[data-tag-color="emerald"]')).to_have_text("科研")
    expect(page.locator("#todo-tag-filters")).to_have_count(0)
    expect(page.locator("#todo-source-filters .todo-tag-chip")).to_contain_text("科研")
    # Undated non-highlighted track step stays out of left nodate bucket
    expect(page.locator("#todo-list .todo-row", has_text="搭建实验环境")).to_have_count(0)

    # 2. Deferred group folded by default
    deferred_group = page.locator('.todo-group[data-group-key="deferred"]')
    expect(deferred_group).to_be_visible()
    expect(deferred_group.locator(".todo-group-heading")).to_have_attribute("aria-expanded", "false")
    expect(deferred_group).to_contain_text("暂缓与搁置")
    deferred_group.locator(".todo-group-heading").click()
    expect(deferred_group).to_contain_text("暂缓的设备采购")

    # 3. Action detail dialog controls: visual tag picker, track_id, tracking_state
    tagged_row.locator(".btn-detail").click()
    detail_dialog = page.locator("#action-detail-dialog")
    expect(detail_dialog).to_be_visible()
    expect(detail_dialog.locator("[data-action-tag-picker]")).to_be_visible()
    expect(detail_dialog.locator('[data-action-tag-picker] .action-tag-chip.is-active')).to_contain_text("科研")
    expect(detail_dialog.locator('select[name="track_id"]')).to_be_visible()
    detail_dialog.locator('select[name="tracking_state"]').select_option("snoozed")
    expect(detail_dialog.locator('input[name="snooze_until"]')).to_be_visible()
    detail_dialog.get_by_role("button", name="保存归类与状态").click()
    expect(page.locator('.todo-group[data-group-key="deferred"]')).to_contain_text("阅读论文笔记")
    page.get_by_role("button", name="关闭事项详情").click()

    # 4. Right-rail Track card: no stale badge, collapsed quick-add toggle, schedule-slot action
    rail_tracks = page.locator("#project-overview-content")
    expect(rail_tracks).to_contain_text("毕设主线")
    expect(rail_tracks).not_to_contain_text("天未推进")
    rail_tracks.locator(".track-step-schedule-btn").first.click()
    expect(page.locator("#schedule-item-modal")).to_be_visible()
    expect(page.locator("#schedule-form-title")).to_have_value("搭建实验环境")
    page.locator("#schedule-item-modal .schedule-modal-close").click()
    expect(rail_tracks.locator(".track-quick-add-form")).to_be_hidden()
    expect(rail_tracks.locator(".track-quick-add-input")).to_be_hidden()
    toggle_btn = rail_tracks.locator(".track-quick-add-toggle").first
    expect(toggle_btn).to_have_attribute("aria-expanded", "false")
    toggle_btn.click()
    expect(toggle_btn).to_have_attribute("aria-expanded", "true")
    expect(rail_tracks.locator(".track-quick-add-input")).to_be_visible()
    expect(rail_tracks.locator(".track-quick-add-input")).to_be_focused()
    rail_tracks.locator(".track-quick-add-input").fill("新增轨道步骤")
    rail_tracks.locator(".track-quick-add-btn").click()
    expect(rail_tracks).to_contain_text("新增轨道步骤")
    expect(rail_tracks.locator(".track-quick-add-input")).to_be_hidden()

    # 5. Right-rail Tomorrow preview
    schedule_rail = page.locator("#today-schedule-content")
    expect(schedule_rail).to_contain_text("明日预告")
    expect(schedule_rail).to_contain_text("明天实验准备")

    # 6. Agent 3-tier mode cards
    page.locator('[data-dashboard-view="agent"]').click()
    expect(page.locator("#agent-mode-full-collaborate")).to_be_visible()
    page.locator("#agent-mode-full-collaborate").check()
    page.fill("#agent-token-name-input", "日常 PA")
    page.locator("#agent-token-create").click()
    expect(page.locator("#agent-tokens-list")).to_contain_text("全协作")
    page.close()
