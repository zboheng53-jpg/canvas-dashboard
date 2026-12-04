import web_common
"""Verify focus actions and reversible project history in the real page."""
from datetime import timedelta
import pytest
from playwright.sync_api import expect
import app as dashboard
import project_store
import schedule_store
from test_visual_regression import register_dashboard_user


@pytest.mark.parametrize("width", [1440, 390])
def test_focus_select_today_complete_and_finished_group(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, "focus")
        p = project_store.create_project(username, {"name": "探索项目"})
        today = dashboard.datetime.now(web_common.CST).date()
        a = project_store.create_task(username, p["id"], {
            "name": "整理一个问题", "highlighted": True,
            "due_date": (today + timedelta(days=7)).isoformat()
        })
        project_store.create_task(username, p["id"], {"name": "此前的计划", "highlighted": True})
        project_store.create_task(username, p["id"], {"name": "未来的计划", "due_date": (today + timedelta(days=8)).isoformat()})
        group = project_store.create_group(username, p["id"], "首次沟通")
        done = project_store.create_task(username, p["id"], {"name": "完成首次交流", "group_id": group["id"]})
        project_store.update_task(username, p["id"], done["id"], {"done": True})
        page.reload()
        todos = page.locator('#todo-list')
        expect(page.locator('.project-focus-card')).to_have_count(0)
        row = todos.locator('.todo-row').filter(has=page.get_by_role('button', name='整理一个问题', exact=True))
        expect(row).to_have_count(1)
        expect(todos.locator('.todo-group').filter(has=page.get_by_role('heading', name='今天', exact=True)).get_by_role('button', name='整理一个问题', exact=True)).to_be_visible()
        expect(todos.locator('.todo-group').filter(has=page.get_by_role('heading', name='今天', exact=True)).get_by_role('button', name='此前的计划', exact=True)).to_be_visible()
        expect(todos.get_by_role('button', name='未来的计划', exact=True)).to_have_count(0)
        expect(page.locator('#src-count-project')).to_have_text('3')
        page.locator('[data-todo-source="custom"]').click()
        expect(row).to_have_count(0)
        page.locator('[data-todo-source="project"]').click()
        expect(row).to_have_count(1)
        if width < 768:
            row.get_by_role('button', name='更多操作', exact=True).click()
            actions = row.locator('.item-mobile-actions')
        else:
            actions = row.locator('.item-desktop-actions')
        with page.expect_response(lambda r: "/api/projects/" in r.url and r.request.method in ("PUT", "POST") and r.ok):
            actions.get_by_role('button', name='完成', exact=True).click()
        expect(todos.locator('[data-group-key="completed"]').get_by_text("整理一个问题")).to_have_count(1)
        assert next(t for t in project_store.load_projects(username)[0]['tasks'] if t['id'] == a['id'])['done']
        page.evaluate("switchDashboardView('overview')")
        page.locator('#project-overview-content').get_by_role('button', name='探索项目', exact=True).click()
        expect(page.locator(".project-current-step-card")).to_have_count(0)
        task = page.locator("#project-detail").get_by_role("button", name="未来的计划", exact=True)
        task.click()
        dialog = page.locator("#action-detail-dialog")
        dialog.locator(".subtask-add-input").fill("下载练习")
        dialog.get_by_role("button", name="添加", exact=True).click()
        checkbox = dialog.get_by_role("checkbox", name="完成子任务：下载练习")
        expect(checkbox).to_be_visible()
        checkbox.check()
        expect(checkbox).to_be_checked()
        dialog.get_by_role("button", name="关闭事项详情").click()
        history = page.locator('#project-detail .project-finished-groups')
        expect(history).to_be_visible()
        assert history.get_attribute('open') is None
        expect(page.get_by_text('暂无未完成任务', exact=True)).to_have_count(0)
        assert page.evaluate('document.documentElement.scrollWidth') <= width
    finally:
        page.close()


def test_project_recycle_restore_and_materials(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, 'recycle')
        p = project_store.create_project(username, {"name": "可恢复项目"})
        a = project_store.create_task(username, p['id'], {"name": "远期方向", "details": "保留原文"})
        page.reload()
        page.locator('#project-overview-content').get_by_role('button', name='可恢复项目', exact=True).click()
        # Ensure recycle bin tab does not exist
        expect(page.get_by_role('button', name='回收站', exact=True)).to_have_count(0)
        expect(page.locator('#project-detail').get_by_role('checkbox', name='完成远期方向', exact=True)).to_be_visible()
        page.locator('.project-task-actions button.is-danger').click()
        page.locator('#project-confirm-modal').get_by_role('button', name='永久删除', exact=True).click()
        expect(page.locator('#project-detail').get_by_role('checkbox', name='完成远期方向', exact=True)).to_have_count(0)
        expect(page.locator('.project-tab-btn[data-tab="active"]')).to_be_visible()
        expect(page.locator('#project-detail h2')).to_have_text('可恢复项目')
        page.locator('.project-more-menu summary').click()
        page.evaluate('renderProjectDetail()')
        expect(page.locator('.project-more-menu')).to_have_attribute('open', '')
        page.get_by_role('button', name='删除项目', exact=True).click()
        with page.expect_response(lambda r: "/api/projects/" in r.url and r.request.method == "DELETE" and r.ok):
            page.locator('#project-confirm-modal').get_by_role('button', name='永久删除', exact=True).click()
        expect(page.locator('#project-manager-list').get_by_role('button')).to_have_count(0)
        assert len(project_store.load_projects(username)) == 0
    finally:
        page.close()


def test_todo_delete_and_date_edit_for_project_task(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, 'deletelinked')
        p = project_store.create_project(username, {"name": "同步项目"})
        day = dashboard.datetime.now(web_common.CST).date().isoformat()
        a = project_store.create_task(username, p['id'], {"name": "今天的原任务", "due_date": day})
        b = project_store.create_task(username, p['id'], {"name": "修改日期的任务", "due_date": day})
        page.reload()
        row_a = page.locator('#todo-list .todo-row').filter(has=page.get_by_role('button', name='今天的原任务', exact=True))
        expect(row_a).to_be_visible()
        row_a.locator('.item-desktop-actions').get_by_role('button', name='删除', exact=True).click()
        with page.expect_response(lambda r: "/api/projects/" in r.url and r.request.method == "DELETE" and r.ok):
            page.locator('#project-confirm-modal').get_by_role('button', name='永久删除', exact=True).click()
        expect(row_a).to_have_count(0)
        tasks = project_store.load_projects(username)[0]['tasks']
        assert not any(t['id'] == a['id'] for t in tasks)

        row_b = page.locator('#todo-list .todo-row').filter(has=page.get_by_role('button', name='修改日期的任务', exact=True))
        expect(row_b).to_be_visible()
        row_b.get_by_role('button', name='修改截止日期', exact=True).click()
        date_input = row_b.locator('input[type="date"]')
        next_day = (dashboard.datetime.now(web_common.CST).date() + timedelta(days=5)).isoformat()
        date_input.fill(next_day)
        page.evaluate('renderUnifiedList()')
        expect(date_input).to_have_value(next_day)
        with page.expect_response(lambda r: "/api/projects/" in r.url and r.request.method == "PUT" and r.ok):
            date_input.press('Enter')
        expect(row_b).to_have_count(0)
        changed = next(t for t in project_store.load_projects(username)[0]['tasks'] if t['id'] == b['id'])
        assert changed['due_date'] == next_day
    finally:
        page.close()


def test_legacy_weekly_schedule_opens_its_own_editor(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, "repeatlinked")
        project = project_store.create_project(username, {"name": "重复项目"})
        task = project_store.create_task(username, project["id"], {"name": "一次练习"})
        day = dashboard.datetime.now(web_common.CST).date()
        schedule_store.create_item(username, "recurring", {
            "title": task["name"], "action_ref": f"project:{project['id']}:{task['id']}",
            "weekday": day.weekday(), "start_date": day.isoformat(), "completed_dates": [day.isoformat()],
            "end_date": (day + timedelta(days=7)).isoformat(), "start_time": "19:00", "end_time": "19:30",
        })
        page.reload()

        timeline = page.locator("#today-schedule-content")
        timeline.get_by_role("button", name="19:00–19:30 一次练习").click()
        modal = page.locator("#schedule-item-modal")
        expect(modal.get_by_role("heading", name="编辑每周日程")).to_be_visible()
        expect(modal.locator("[name=title]")).to_be_editable()
        expect(modal.get_by_text("仅本次")).to_have_count(0)
        modal.locator("[name=title]").fill("每周练习时间")
        with page.expect_response(lambda r: "/api/schedule/recurring/" in r.url and r.request.method == "PUT" and r.ok):
            modal.get_by_role("button", name="保存事项").click()

        expect(timeline.get_by_role("button", name="19:00–19:30 每周练习时间")).to_be_visible()
        expect(page.locator("#todo-list").get_by_role("button", name="每周练习时间")).to_have_count(0)
        assert project_store.load_projects(username)[0]["tasks"][0]["name"] == "一次练习"
    finally:
        page.close()
