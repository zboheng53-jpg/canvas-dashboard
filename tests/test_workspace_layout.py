import web_common
"""Dense desktop weeks must keep every time band visible and every item reachable."""

import pytest
from playwright.sync_api import expect

import app as dashboard
import browser_env
import project_store
import schedule_store
from test_visual_regression import register_dashboard_user


@pytest.mark.parametrize("width,height", [(1536, 832), (1280, 720)])
def test_dense_week_fits_and_overflow_opens_the_selected_time_block(live_app, browser, width, height):
    page = browser.new_page(viewport={"width": width, "height": height})
    try:
        username = register_dashboard_user(page, live_app, "dense")
        day = dashboard.datetime.now(web_common.CST).date().isoformat()
        project = project_store.create_project(username, {"name": "英语练习"})
        project_store.create_task(username, project["id"], {
            "name": "待办计划", "planned_on": day,
        })
        for i in range(12):
            schedule_store.create_item(username, "one_off", {
                "title": f"晚间复盘 {i + 1:02}", "date": day,
                "start_time": "19:00", "end_time": "19:30", "details": "带上听力练习材料",
            })
        page.reload()
        page.get_by_role("button", name="日程与课表", exact=True).click()
        page.wait_for_selector(".period-cell")
        expect(page.locator("#schedule-timetable-grid")).to_be_visible()
        # 周视图的三个时段高度按容器均分，重载后要等布局与后台刷新都停下来再量。
        browser_env.wait_for_layout_settled(page)
        evening = page.locator(f'.period-cell[data-date="{day}"][data-period="eve"]')
        expect(evening.get_by_role("button", name="19:00–19:30 晚间复盘 01", exact=True)).to_be_visible()
        rects = page.locator(f'.period-cell[data-date="{day}"]').evaluate_all(
            "nodes => nodes.map(e => { const r=e.getBoundingClientRect(); return {top:r.top,bottom:r.bottom,height:r.height}; })"
        )
        assert len(rects) == 3
        assert all(0 <= r["top"] < r["bottom"] <= height for r in rects)
        # 三个时段均分容器高度，<1px 只容纳亚像素取整
        assert max(r["height"] for r in rects) - min(r["height"] for r in rects) < 1
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        grid = page.locator("#schedule-timetable-grid")
        assert "成长" not in grid.inner_text() and "责任" not in grid.inner_text()
        expect(grid.get_by_text("待办计划")).to_have_count(0)
        cell = evening
        more = cell.locator(".period-more")
        expect(more).to_be_visible()
        assert cell.locator(".period-event:visible").count() >= 1
        more.click()
        dialog = page.locator("#period-entries-dialog")
        expect(dialog.locator(".period-event")).to_have_count(12)
        dialog.get_by_role("button", name="19:00–19:30 晚间复盘 12", exact=True).click()
        editor = page.locator("#schedule-item-modal")
        expect(editor).to_be_visible()
        expect(dialog).not_to_be_visible()
        expect(editor.locator("[name=details]")).to_have_value("带上听力练习材料")
        editor.locator("[name=title]").fill("复盘课题讨论")
        editor.get_by_role("button", name="保存事项").click()
        expect(editor).not_to_be_visible()
        items = schedule_store.load_items(username)["one_off"]
        assert any(item["title"] == "复盘课题讨论" for item in items)
    finally:
        page.close()
