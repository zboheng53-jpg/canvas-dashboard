import json
import web_common
from datetime import timedelta
import pytest
from playwright.sync_api import expect
import app as dashboard
import project_store
import schedule_store
from conftest import FIXED_NOW
from test_visual_regression import register_dashboard_user


def test_today_workspace_browser(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, "ws")
        today = dashboard.datetime.now(web_common.CST).date()

        # 1. Model 8-step project
        p = project_store.create_project(username, {
            "name": "毕业设计论文",
            "objective": "完成毕业论文初稿与盲审材料",
            "materials": "导师给出的参考文献与实验要求",
        })

        # Step 1: current action
        s1 = project_store.create_task(username, p["id"], {
            "name": "撰写绪论与研究背景",
            "highlighted": True,
            "due_date": (today + timedelta(days=10)).isoformat(),
            "details": "包含国内外现状分析、主要创新点与论文结构安排。",
        })
        # Step 2: missed plan (planned_on < today, not genuinely overdue)
        s2 = project_store.create_task(username, p["id"], {
            "name": "整理前期仿真数据",
            "highlighted": True,
        })
        # Step 3-6: future roadmap steps
        s3 = project_store.create_task(username, p["id"], {
            "name": "核心算法实现",
            "due_date": (today + timedelta(days=1)).isoformat(),
        })
        s4 = project_store.create_task(username, p["id"], {
            "name": "实验对比分析",
            "due_date": (today + timedelta(days=3)).isoformat(),
        })
        s5 = project_store.create_task(username, p["id"], {
            "name": "撰写结论与展望",
            "due_date": (today + timedelta(days=7)).isoformat(),
        })
        s6 = project_store.create_task(username, p["id"], {
            "name": "格式排版与查重",
        })
        # Steps 7-8: completed steps
        s7 = project_store.create_task(username, p["id"], {"name": "课题立项评审"})
        project_store.update_task(username, p["id"], s7["id"], {"done": True})
        s8 = project_store.create_task(username, p["id"], {"name": "文献综述撰写"})
        project_store.update_task(username, p["id"], s8["id"], {"done": True})

        # 2. Model scheduled course/event for today
        schedule_store.create_item(username, "one_off", {
            "title": "导师例会交流",
            "date": today.isoformat(),
            "start_time": "14:00",
            "end_time": "15:00",
        })

        # 3. Model ordinary unscheduled due item (due today)
        page.evaluate("""async (todayStr) => {
            await fetch('/api/custom/todos', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': window.CSRF_TOKEN},
                body: JSON.stringify({text: '提交学期选课确认表', due_date: todayStr})
            });
        }""", today.isoformat())

        page.reload()
        page.wait_for_selector(".dashboard-shell")

        # ---- Verification A: Homepage one track card ----
        overview_projects = page.locator("#project-overview-content")
        proj_rows = overview_projects.locator(".track-rail-item")
        expect(proj_rows).to_have_count(1)
        expect(proj_rows.first).to_contain_text("毕业设计论文")
        expect(proj_rows.first).not_to_contain_text("天未推进")
        expect(proj_rows.first).to_contain_text("2/8")

        # ---- Verification B: Inline next 1-2 steps & collapsed quick-add, no materials flood ----
        expect(proj_rows.first.locator(".track-step-row")).to_have_count(2)
        expect(proj_rows.first).to_contain_text("撰写绪论与研究背景")
        expect(proj_rows.first).to_contain_text("整理前期仿真数据")
        expect(proj_rows.first.locator(".track-quick-add-form")).to_be_hidden()
        expect(proj_rows.first.locator(".track-quick-add-input")).to_be_hidden()
        quick_toggle = proj_rows.first.locator(".track-quick-add-toggle")
        expect(quick_toggle).to_be_visible()
        expect(quick_toggle).to_have_attribute("aria-expanded", "false")
        quick_toggle.click()
        expect(quick_toggle).to_have_attribute("aria-expanded", "true")
        expect(proj_rows.first.locator(".track-quick-add-form")).to_be_visible()
        expect(proj_rows.first.locator(".track-quick-add-input")).to_be_visible()
        expect(proj_rows.first.locator(".track-quick-add-input")).to_be_focused()
        proj_rows.first.locator(".track-quick-add-input").press("Escape")
        expect(quick_toggle).to_have_attribute("aria-expanded", "false")
        expect(proj_rows.first.locator(".track-quick-add-form")).to_be_hidden()
        expect(page.locator("#project-overview-content").get_by_text("实验对比分析")).to_have_count(0)
        expect(page.locator("#project-overview-content").get_by_text("导师给出的参考文献与实验要求")).to_have_count(0)

        # ---- Verification C: Deadline visible on homepage ----
        deadlines_card = page.locator("#todo-list [data-group-key=today]")
        expect(deadlines_card).to_be_visible()
        expect(deadlines_card).to_contain_text("提交学期选课确认表")

        # ---- Verification D: Timeline only scheduled items ----
        timeline = page.locator("#today-schedule-content")
        expect(timeline).to_be_visible()
        expect(timeline).to_contain_text("导师例会交流")
        # Unscheduled deadline should NOT be in timeline
        expect(timeline.get_by_text("提交学期选课确认表")).to_have_count(0)
        # Project steps should NOT be in timeline
        expect(timeline.get_by_text("撰写绪论与研究背景")).to_have_count(0)

        # The central composer preserves drafts
        expect(page.locator('#todo-list')).to_be_visible()
        page.fill('#new-todo-input', '保留这条待办草稿')
        expect(page.locator('#new-todo-input')).to_have_value('保留这条待办草稿')
        assert page.locator('#todo-list').count() == 1
        expect(page.locator('#dashboard-right-rail #today-schedule-card')).to_be_visible()
        assert page.locator('#today-schedule-card').bounding_box()['y'] > page.locator('#long-term-projects-card').bounding_box()['y']

        # ---- Verification E: Track Drawer Detail ----
        proj_rows.first.locator(".track-rail-name-btn").click()
        drawer = page.locator("#track-drawer-dialog")
        expect(drawer).to_be_visible()
        detail = page.locator("#track-drawer-detail")
        expect(detail.locator(".track-detail-title")).to_have_text("毕业设计论文")

        detail.locator(".track-drawer-step-title", has_text="撰写绪论与研究背景").click()
        modal = page.locator("#action-detail-dialog")
        expect(modal).to_contain_text("包含国内外现状分析、主要创新点与论文结构安排。")
        modal.get_by_role("button", name="关闭事项详情").click()

        # Steps list shows all pending steps directly
        expect(detail.locator(".track-drawer-steps").first).to_be_visible()
        expect(detail.get_by_text("核心算法实现")).to_be_visible()
        expect(detail.get_by_text("实验对比分析")).to_be_visible()

        # Completed tasks all in one collapsed section
        history = detail.locator(".track-drawer-completed")
        expect(history).to_be_visible()
        assert history.get_attribute("open") is None
        page.get_by_role("button", name="关闭长期主线").click()

        # ---- Verification F: Missed planned step stays in TODAY ----
        expect(page.locator("#dashboard-view-overview")).to_be_visible()

        # Missed plan stays in today group
        today_group = page.locator("#todo-list .todo-group").filter(has=page.get_by_role("heading", name="今天", exact=True))
        expect(today_group).to_be_visible()
        expect(today_group.get_by_text("整理前期仿真数据")).to_be_visible()

        # Completing the current step updates drawer progress.
        proj_rows.first.locator(".track-rail-name-btn").click()
        detail.get_by_role("checkbox", name="完成步骤：撰写绪论与研究背景").check()
        expect(detail.locator(".track-detail-meta-row")).to_contain_text("3/8")

    finally:
        page.close()
