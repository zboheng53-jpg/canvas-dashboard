"""Browser tests for track schedule sync, streamlined custom tags UX, and agent placeholder."""
from playwright.sync_api import expect

import project_store
from test_visual_regression import register_dashboard_user


def test_track_schedule_syncs_to_todo_list_and_today_schedule(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, "tracksync")
        track = project_store.create_track(username, {"name": "科研 | 异构协同"})
        project_store.create_task(username, track["id"], {"name": "跑通单机规划仿真"})

        page.reload()
        # Before scheduling, undated non-highlighted track step is not in middle todo list
        expect(page.locator("#todo-list .todo-row", has_text="跑通单机规划仿真")).to_have_count(0)

        # Click "排进日程" from right-rail Track card
        rail = page.locator("#project-overview-content")
        rail.locator(".track-step-schedule-btn").first.click()
        modal = page.locator("#schedule-item-modal")
        expect(modal).to_be_visible()
        expect(page.locator("#schedule-form-title")).to_have_value("跑通单机规划仿真")
        modal.get_by_role("button", name="保存事项", exact=True).click()
        expect(modal).to_be_hidden()

        # Both bottom-right Today Schedule AND middle Todo List now show the task
        expect(page.locator("#today-schedule-card")).to_contain_text("跑通单机规划仿真")
        expect(page.locator("#todo-list .todo-row", has_text="跑通单机规划仿真")).to_have_count(1)
    finally:
        page.close()


def test_streamlined_custom_tags_and_agent_placeholder(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        register_dashboard_user(page, live_app, "tagux")

        # 1. Single unified filter row: no second tag strip, clear "+ 标签" button always visible
        expect(page.locator("#new-todo-tag")).to_have_count(0)
        expect(page.locator("#todo-tag-filters")).to_have_count(0)
        expect(page.locator("#todo-source-manager summary")).to_contain_text("显示来源")
        add_tag_btn = page.locator("#btn-add-tag")
        expect(add_tag_btn).to_be_visible()

        # 2. Create "健身" directly via "+ 标签" with visual color swatch (orange) — no text color names
        add_tag_btn.click()
        pop = page.locator("#todo-tag-popover")
        expect(pop).to_be_visible()
        expect(pop.locator(".todo-tag-swatch")).to_have_count(10)
        pop.locator(".todo-tag-popover-input").fill("健身")
        pop.locator('.todo-tag-swatch[data-tag-color="orange"]').click()
        expect(pop.locator('.todo-tag-preview-pill[data-tag-color="orange"]')).to_contain_text("健身")
        with page.expect_response(lambda r: "/api/tags" in r.url and r.request.method == "POST" and r.ok):
            pop.locator(".todo-tag-create-submit").click()
        expect(page.locator("#todo-source-filters .todo-tag-chip", has_text="健身")).to_be_visible()
        # Click "+ 标签" again to toggle closed (按下去有回应，再按能收回)
        add_tag_btn.click()
        expect(page.locator("#todo-tag-popover")).to_have_count(0)

        # 3. Add one untagged custom todo and one "#科研" todo -> exact partition counts sum to 全部
        input_el = page.locator("#new-todo-input")
        input_el.fill("买水杯")
        with page.expect_response(lambda r: "/api/custom/todos" in r.url and r.request.method == "POST" and r.ok):
            page.locator("#btn-add-todo").click()
        input_el.fill("写实验周报 #科研")
        with page.expect_response(lambda r: "/api/custom/todos" in r.url and r.request.method == "POST" and r.ok):
            page.locator("#btn-add-todo").click()

        row_lab = page.locator("#todo-list .todo-row", has_text="写实验周报")
        expect(row_lab).to_be_visible()
        expect(row_lab.locator(".ui-source-tag--tagged")).to_have_text("科研")
        # Fixture seeds 1 Canvas assignment: Canvas 1 + 自定义 1 + 科研 1 = 全部 3
        expect(page.locator('[data-todo-source="all"]')).to_have_text("全部 3")
        expect(page.locator('[data-todo-source="canvas"]')).to_have_text("Canvas 1")
        expect(page.locator('[data-todo-source="custom"]')).to_have_text("自定义 1")
        expect(page.locator("#todo-source-filters .todo-tag-chip", has_text="科研")).to_contain_text("1")

        # Clicking "自定义" filters strictly to untagged custom items, clicking again returns to 全部
        page.locator('[data-todo-source="custom"]').click()
        expect(page.locator("#todo-list .todo-row", has_text="买水杯")).to_be_visible()
        expect(page.locator("#todo-list .todo-row", has_text="写实验周报")).to_have_count(0)
        page.locator('[data-todo-source="custom"]').click()
        expect(page.locator('[data-todo-source="all"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#todo-list .todo-row")).to_have_count(3)

        # 4. Single-select tag filter auto-tags next added todo & reveals active quick-edit icon
        research_chip = page.locator("#todo-source-filters .todo-tag-chip", has_text="科研")
        research_chip.click()
        expect(page.locator('[data-todo-source="all"]')).to_have_attribute("aria-pressed", "false")
        expect(research_chip).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#todo-source-filters .todo-tag-active-edit")).to_be_visible()
        expect(page.locator("#todo-composer-tag-context")).to_be_visible()
        expect(page.locator("#todo-composer-tag-context")).to_contain_text("新待办将自动归入")

        input_el.fill("整理文献")
        with page.expect_response(lambda r: "/api/custom/todos" in r.url and r.request.method == "POST" and r.ok):
            page.locator("#btn-add-todo").click()
        row2 = page.locator("#todo-list .todo-row", has_text="整理文献")
        expect(row2.locator(".ui-source-tag--tagged")).to_have_text("科研")

        # Click active tag chip again -> returns to 全部 and hides active edit icon
        research_chip.click()
        expect(page.locator("#todo-composer-tag-context")).to_be_hidden()
        expect(page.locator("#todo-source-filters .todo-tag-active-edit")).to_have_count(0)
        expect(page.locator('[data-todo-source="all"]')).to_have_attribute("aria-pressed", "true")

        # 5. Click tag pill -> opens unified #todo-tag-popover -> click active tag removes it
        row2.locator(".ui-source-tag--tagged").click()
        pop = page.locator("#todo-tag-popover")
        expect(pop).to_be_visible()
        with page.expect_response(lambda r: "/api/custom/todos/" in r.url and r.request.method == "PUT" and r.ok):
            pop.locator(".todo-tag-popover-pick", has_text="科研").click()
        expect(pop).to_have_count(0)
        expect(row2.locator(".ui-source-tag--custom")).to_have_text("自定义")
        expect(page.locator('[data-todo-source="custom"]')).to_have_text("自定义 2")

        # 6. Click "自定义" pill -> type "英语" -> pick visual color "pink" -> create & apply inline
        row2.locator(".ui-source-tag--custom").click()
        pop = page.locator("#todo-tag-popover")
        expect(pop).to_be_visible()
        pop.locator(".todo-tag-popover-input").fill("英语")
        pop.locator('.todo-tag-popover-quickcreate .todo-tag-swatch[data-tag-color="pink"]').click()
        with page.expect_response(lambda r: "/api/tags" in r.url and r.request.method == "POST" and r.ok):
            pop.locator(".todo-tag-popover-create").click()
        expect(row2.locator('.ui-source-tag--tagged[data-tag-color="pink"]')).to_have_text("英语")

        # 7. Select "英语" chip and use active edit icon -> recolor to amber in 1 click
        eng_chip = page.locator("#todo-source-filters .todo-tag-chip", has_text="英语")
        eng_chip.click()
        page.locator("#todo-source-filters .todo-tag-active-edit").click()
        pop = page.locator("#todo-tag-popover")
        expect(pop).to_be_visible()
        with page.expect_response(lambda r: "/api/tags/" in r.url and r.request.method == "PUT" and r.ok):
            pop.locator('.todo-tag-swatch[data-tag-color="amber"]').click()
        expect(row2.locator('.ui-source-tag--tagged[data-tag-color="amber"]')).to_have_text("英语")
        page.keyboard.press("Escape")

        # 8. Action detail modal uses the same visual tag chips (no bare text select)
        row2.locator(".btn-detail").click()
        detail_dialog = page.locator("#action-detail-dialog")
        expect(detail_dialog).to_be_visible()
        expect(detail_dialog.locator('select[name="tag_id"]')).to_have_count(0)
        expect(detail_dialog.locator('[data-action-tag-picker] .action-tag-chip.is-active')).to_contain_text("英语")
        detail_dialog.locator('[data-action-tag-picker] .action-tag-chip', has_text="健身").click()
        with page.expect_response(lambda r: "/api/actions/" in r.url and r.request.method == "PUT" and r.ok):
            detail_dialog.get_by_role("button", name="保存归类与状态").click()
        expect(detail_dialog.locator('[data-action-tag-picker] .action-tag-chip.is-active')).to_contain_text("健身")
        page.get_by_role("button", name="关闭事项详情").click()
        expect(detail_dialog).to_be_hidden()
        expect(page.locator("#todo-source-filters .todo-tag-chip", has_text="健身")).to_contain_text("1")

        # 9. Agent connection name placeholder uses AI clients instead of devices
        page.locator('[data-dashboard-view="agent"]').click()
        placeholder = page.locator("#agent-token-name-input").get_attribute("placeholder") or ""
        assert "Claude" in placeholder
        assert "主力电脑" not in placeholder
    finally:
        page.close()
