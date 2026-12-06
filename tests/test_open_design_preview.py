import shutil
from pathlib import Path

import pytest
from flask import url_for

import app as dashboard_app

from scripts.export_open_design_preview import export_preview


def test_export_open_design_preview_renders_jinja_and_uses_relative_assets(tmp_path: Path):
    output = export_preview(tmp_path / "index.html", username="预览同学")
    html = output.read_text(encoding="utf-8")

    assert "{% include" not in html
    assert "{{ username }}" not in html
    assert "预览同学" in html
    with dashboard_app.app.test_request_context():
        for filename in ("css/dashboard.css", "js/projects.js"):
            relative_url = url_for("static", filename=filename).replace("/static/", "../assets/")
            assert f'"{relative_url}"' in html
    assert "window.__OPEN_DESIGN_PREVIEW__ = true" in html
    assert 'src="../assets/js/open-design-mock.js"' in html


def test_project_overview_initializes_on_production_hostname():
    script = (Path(__file__).parents[1] / "frontend" / "assets" / "js" / "projects.js").read_text(encoding="utf-8")

    assert "canvas-dashboard.xyz" not in script


def test_exported_preview_loads_project_and_schedule_mock_data(tmp_path: Path, browser):
    preview_root = tmp_path / "frontend"
    shutil.copytree(Path(__file__).parents[1] / "frontend" / "assets", preview_root / "assets")
    output = export_preview(preview_root / "open-design-preview" / "index.html")

    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    browser_errors = []
    page.on("pageerror", lambda error: browser_errors.append(str(error)))
    try:
        page.goto(output.as_uri())
        assert page.evaluate("window.__OPEN_DESIGN_MOCK_READY__") is True
        assert page.evaluate("fetch('/api/projects').then((response) => response.json())")["projects"][0]["name"] == "自动化课程设计"
        try:
            page.locator("#project-overview-content").get_by_text("自动化课程设计").wait_for(timeout=3_000)
        except Exception as error:
            raise AssertionError(f"Project fixture did not render: {browser_errors}") from error
        page.locator("#today-schedule-content strong").filter(has_text="自动控制原理").first.wait_for()

        dashboard_grid = page.locator(".dashboard-grid")
        assert dashboard_grid.evaluate(
            "element => getComputedStyle(element).gridTemplateColumns"
        ) == "240px 1152px"
        assert dashboard_grid.evaluate("element => getComputedStyle(element).gap") == "24px"
        workspace_stack = page.locator(".workspace-stack")
        assert workspace_stack.evaluate(
            "element => getComputedStyle(element).gridTemplateColumns"
        ) == "816px 320px"
        assert workspace_stack.evaluate("element => getComputedStyle(element).gap") == "16px"
        assert page.evaluate("document.documentElement.scrollWidth") == 1440

        dashboard_title = page.locator(".card.enter-main-card .header-left-group h2")
        assert "Noto Serif SC" in dashboard_title.evaluate(
            "element => getComputedStyle(element).fontFamily"
        )
        overview_proj = page.locator("#project-overview-content .proj").first
        assert overview_proj.count() == 1
        page.locator("#project-overview-content .track-rail-item").wait_for()
        expect_text = page.locator("#project-overview-content").inner_text()
        assert "天未推进" not in expect_text
        assert "完成状态空间模型" in expect_text

        schedule_row = page.locator("#today-schedule-content .period-event").first
        assert schedule_row.locator(".period-event-time").evaluate("element => getComputedStyle(element).fontSize") == "11px"
        page.locator("#today-schedule-content").get_by_text("明日预告").wait_for()
        page.locator("#today-schedule-content").get_by_text("状态空间模型推演").wait_for()

        page.locator("#todo-list .ui-source-tag--tagged[data-tag-color='indigo']").first.wait_for()
        page.locator("#todo-list .ui-source-tag--custom").first.wait_for()

        page.locator("#project-overview-content .track-rail-name-btn", has_text="自动化课程设计").click()
        page.locator("#track-drawer-dialog").wait_for()
        page.locator("#track-drawer-detail").get_by_text("自动化课程设计").wait_for()
        page.locator("#track-drawer-detail .track-drawer-step-row").first.wait_for()
        page.get_by_role("button", name="关闭长期主线").click()

        page.get_by_role("button", name="日程与课表").click()
        page.locator("#dashboard-view-schedule").wait_for()
        page.locator("#schedule-management-summary").get_by_text("已导入 1 门课程").wait_for(state="attached")
        assert not browser_errors
    finally:
        page.close()
