import re
from datetime import datetime, timedelta, timezone

import pytest

import auth
import recurring_todo_store
from action_contract import ActionValidationError
from platform_state import PlatformStateStore, build_platform_todos_response
from services import workspace
from storage import read_json_file, write_json_file

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 9, 29, 12, tzinfo=CST)


@pytest.mark.parametrize("id_type", [str, int])
def test_completed_platform_items_survive_expiry_and_missing_upstream_entry(tmp_path, id_type):
    path = tmp_path / "cache.json"
    item_id = id_type(3)
    source = [{"id": item_id, "title": "旧作业", "due_ts": "2026-09-23"}]
    write_json_file(path, source)
    store = PlatformStateStore(lambda _: tmp_path / "state.json", id_type, cache_filename="cache.json")
    store.update("alice", "complete", item_id)
    state = store.load("alice")
    response = build_platform_todos_response({"data": []}, state, now=NOW)
    assert response["data"][0]["done"] is True and response["deleted"] == []
    assert read_json_file(path, []) == source
    store.update("alice", "uncomplete", item_id)
    assert not build_platform_todos_response({"data": source}, store.load("alice"), now=NOW)["data"][0].get("done")


def test_overdue_platform_completion_keeps_local_due_override(tmp_path):
    store = PlatformStateStore(lambda _: tmp_path / "state.json", str)
    item = {"id": "one", "due_ts": "2026-09-23"}
    store.update("alice", "complete", "one")
    store.update_override("alice", "one", {"due_ts": "2026-09-25"})
    response = build_platform_todos_response({"data": [item]}, store.load("alice"), now=NOW)
    assert response["data"][0]["due_ts"] == "2026-09-25"
    assert response["data"][0]["done"] is True


def test_custom_list_retains_completed_overdue_todos(isolated_data):
    auth.register("alice", "password1")
    path = isolated_data / "users/alice/custom_todos.json"
    write_json_file(path, [
        {"id": 1, "text": "完成且过期", "done": True, "due_date": "2026-09-23", "completed_at": NOW.isoformat(), "request_id": "old"},
        {"id": 2, "text": "完成但未截止", "done": True, "due_date": "2026-09-30"},
        {"id": 3, "text": "完成且无截止", "done": True, "due_date": None},
        {"id": 4, "text": "未完成且逾期", "done": False, "due_date": "2026-09-23"},
    ])
    todos = workspace._load_todos("alice")
    assert [t["id"] for t in todos] == [1, 2, 3, 4]
    assert [t["id"] for t in read_json_file(path, [])] == [1, 2, 3, 4]


def test_recurring_completion_can_be_undone_after_deadline(isolated_data):
    auth.register("alice", "password1")
    series = recurring_todo_store.create_series("alice", {"title": "每周作业", "first_due_date": "2026-09-23", "interval_weeks": 1})
    recurring_todo_store.complete_occurrence("alice", series["id"], "2026-09-23", True)
    items = recurring_todo_store.get_homepage_items("alice", today=NOW.date())
    assert len(items) == 1 and items[0]["due_date"] == "2026-09-30"
    items = recurring_todo_store.get_homepage_items("alice", today=NOW.date(), include_completed=True)
    assert any(item["done"] and item["due_date"] == "2026-09-23" for item in items)
    recurring_todo_store.complete_occurrence("alice", series["id"], "2026-09-23", False)
    assert recurring_todo_store.get_homepage_items("alice", today=NOW.date())[0]["due_date"] == "2026-09-23"
    assert recurring_todo_store.get_series("alice", 1) is not None


def test_dashboard_four_deadline_states(live_app, isolated_data, browser, test_now):
    # Actual renderer, server cleanup, and computed colors; no production data.
    # Offsets stay inside the 3-day yellow window so the case does not depend on
    # where the rolling 7-day "本周内" boundary falls on the real clock.
    auth.register("deadlineuser", "strong-password")
    day = lambda offset: (test_now.date() + timedelta(days=offset)).isoformat()
    write_json_file(isolated_data / "users/deadlineuser/custom_todos.json", [
        {"id": 1, "text": "完成过期应保留", "done": True, "due_date": day(-1), "request_id": "fixture-old"},
        {"id": 2, "text": "完成未截止应沉底", "done": True, "due_date": day(3)},
        {"id": 3, "text": "未完成逾期应标红", "done": False, "due_date": day(-1)},
        {"id": 4, "text": "未完成三天内应标黄", "done": False, "due_date": day(2)},
        {"id": 5, "text": "未完成今日应标红", "done": False, "due_date": day(0)},
        {"id": 6, "text": "未完成无日期沉底", "done": False, "due_date": None},
    ])
    page = browser.new_page()
    page.goto(live_app + "/login")
    page.fill("#login-username", "deadlineuser")
    page.fill("#login-password", "strong-password")
    page.click("#login-form button")
    page.wait_for_url(live_app + "/")
    from playwright.sync_api import expect
    expect(page.locator('.todo-row').filter(has_text="未完成逾期应标红")).to_be_visible()
    completed = page.locator('[data-group-key="completed"]')
    expect(completed).to_have_count(1)
    if completed.locator('.todo-group-heading').get_attribute('aria-expanded') == 'false':
        completed.locator('.todo-group-heading').click()
    expect(completed).to_contain_text("完成未截止应沉底")
    expect(completed).to_contain_text("完成过期应保留")
    # 固定分组层次：已逾期 → 今天 → 无日期，且不再有「明天」「此前未完成」。
    keys = page.locator(".todo-group").evaluate_all("nodes => nodes.map(n => n.dataset.groupKey)")
    assert "tomorrow" not in keys and "previous" not in keys
    assert keys == [k for k in ["overdue", "today", "next3", "later", "nodate", "completed"] if k in keys]
    assert keys.index("overdue") < keys.index("today")
    assert keys.index("today") < keys.index("nodate")
    assert "completed" not in keys or keys[-1] == "completed"
    # 视觉语言：截止标签始终是同一枚胶囊（圆角 999px + 淡底色），只换字色与底色深浅——
    # 逾期＝红字粉底且整行红底，今天＝红字粉底但整行白底，三天内＝黄字黄底，无日期＝灰蓝字浅灰底。
    expected = {
        "未完成逾期应标红": ("rgb(214, 69, 69)", "rgb(253, 240, 240)"),
        "未完成今日应标红": ("rgb(214, 69, 69)", "rgb(253, 240, 240)"),
        "未完成三天内应标黄": ("rgb(176, 114, 8)", "rgb(253, 246, 231)"),
        "未完成无日期沉底": ("rgb(91, 100, 114)", "rgb(243, 246, 249)"),
    }
    for title, (color, background) in expected.items():
        row = page.locator('.todo-row').filter(has_text=title)
        due = row.locator('.item-due')
        expect(due).to_have_css("color", color)
        expect(due).to_have_css("background-color", background)
        expect(due).to_have_css("border-radius", "999px")
    # 行底色只区分逾期与今天：逾期整行柔粉底（#fef5f5），今天与三天内都不铺底色。
    overdue_row = page.locator('.todo-row').filter(has_text="未完成逾期应标红")
    expect(overdue_row).to_have_class(re.compile(r"\bui-list-item--danger\b"))
    expect(overdue_row).to_have_css("background-color", "rgb(254, 245, 245)")
    for title in ["未完成今日应标红", "未完成三天内应标黄"]:
        plain_row = page.locator('.todo-row').filter(has_text=title)
        expect(plain_row).not_to_have_class(re.compile(r"\bui-list-item--(danger|warning)\b"))
        expect(plain_row).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    assert [t["id"] for t in read_json_file(isolated_data / "users/deadlineuser/custom_todos.json", [])] == [1, 2, 3, 4, 5, 6]
    page.close()


def test_consecutive_overdue_rows_render_as_separated_mini_cards(live_app, isolated_data, browser, test_now):
    """Consecutive overdue rows must stay visually separated with rounded corners and no left inset stripe."""
    auth.register("overduesep", "strong-password")
    day = lambda offset: (test_now.date() + timedelta(days=offset)).isoformat()
    write_json_file(isolated_data / "users/overduesep/custom_todos.json", [
        {"id": 1, "text": "逾期任务一", "done": False, "due_date": day(-2)},
        {"id": 2, "text": "逾期任务二", "done": False, "due_date": day(-1)},
    ])
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    page.goto(live_app + "/login")
    page.fill("#login-username", "overduesep")
    page.fill("#login-password", "strong-password")
    page.click("#login-form button")
    page.wait_for_url(live_app + "/")
    from playwright.sync_api import expect

    first = page.locator('.todo-row').filter(has_text="逾期任务一")
    second = page.locator('.todo-row').filter(has_text="逾期任务二")
    expect(first).to_be_visible()
    expect(second).to_be_visible()

    metrics = page.evaluate("""() => {
        const rows = Array.from(document.querySelectorAll('[data-group-key="overdue"] .todo-row'));
        return rows.map((row) => {
            const rect = row.getBoundingClientRect();
            const style = getComputedStyle(row);
            return {
                top: rect.top,
                bottom: rect.bottom,
                borderRadius: parseFloat(style.borderTopLeftRadius),
                boxShadow: style.boxShadow,
            };
        });
    }""")
    assert len(metrics) == 2
    vertical_gap = metrics[1]["top"] - metrics[0]["bottom"]
    assert vertical_gap >= 4, f"Expected >= 4px vertical gap between consecutive overdue rows, got {vertical_gap}px"
    for item in metrics:
        assert item["borderRadius"] >= 8, f"Expected border-radius >= 8px, got {item['borderRadius']}px"
        assert item["boxShadow"] in ("none", ""), f"Expected no left box-shadow stripe, got {item['boxShadow']}"
    page.close()
