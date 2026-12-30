import app
import apple_calendar
import platform_sync
import project_store
import recurring_todo_store
import schedule_store
import user_paths
from playwright.sync_api import expect
from storage import write_json_file
from test_action_workspace import workspace
from test_agent_v2 import issue, tool
from test_frontend_playwright import register_dashboard_user
from task_state import personal_task_fields


def test_platform_state_uses_same_overlays_across_views(workspace):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "ketangpai_cache.json", {"items": [
        {"id": key, "title": key, "due_ts": "2099-01-02", "remote_status": remote}
        for key, remote in (
            ("hidden", "submitted"), ("reopened", "submitted"), ("manual", "pending"),
            ("expired", "pending"), ("deferred", "pending"),
        )
    ]})
    write_json_file(folder / "ketangpai_state.json", {
        "hidden": ["hidden"], "reopened": ["reopened"], "completed": ["manual"],
        "expired_deleted": ["expired"], "tracking": {"deferred": {"tracking_state": "snoozed", "snooze_until": "2099-01-01"}},
    })
    web = {t["id"]: t for t in client.get("/api/ketangpai/todos?cache_only=1").get_json()["data"]}
    assert set(web) == {"hidden", "reopened", "manual", "deferred"}
    assert web["manual"]["unsubmitted_warning"] is True
    assert web["reopened"]["done"] is False and web["reopened"]["remote_status"] == "submitted"
    assert web["deferred"]["is_deferred"] is True
    token = issue(client, headers)["token"]
    agent = {t["title"]: t for t in tool(client, token, "list_tasks", {"status": "all"}).get_json()["tasks"]}
    assert set(agent) == set(web)
    assert agent["hidden"]["status"] == "ignored"
    assert agent["manual"]["status"] == "completed" and agent["manual"]["unsubmitted_warning"]
    assert agent["reopened"]["status"] == "pending"
    assert agent["deferred"]["is_deferred"] is True
    snapshot = client.get("/api/agenda?start=2099-01-02&end=2099-01-02").get_json()["days"][0]["deadlines"]
    assert {t["title"] for t in snapshot} == {"reopened", "manual", "deferred"}


def test_completed_or_skipped_personal_tasks_are_not_deferred(isolated_data):
    track = project_store.create_track("alice", {"name": "主线"})
    step = project_store.create_task("alice", track["id"], {"name": "已完成", "done": True, "tracking_state": "someday"})
    assert step["task_status"] == "completed" and not step["is_deferred"]
    series = recurring_todo_store.create_series("alice", {"title": "周期", "first_due_date": "2099-01-01"})
    recurring_todo_store.update_occurrence("alice", series["id"], "2099-01-01", {"tracking_state": "someday"})
    recurring_todo_store.skip_occurrence("alice", series["id"], "2099-01-01")
    occurrence = recurring_todo_store.get_occurrence_by_ref("alice", f"recurring:{series['id']}:2099-01-01")
    assert occurrence["status"] == "skipped" and occurrence["task_status"] == "ignored"
    assert not occurrence["is_deferred"]
    item = personal_task_fields({"tracking_state": "snoozed", "snooze_until": "2026-07-09"}, today_iso="2026-07-09")
    assert item["surfaced_from_snooze"] and not item["is_deferred"]


def test_canonical_platform_ref_matches_legacy_and_delta(workspace):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    canonical = "canvas:assignment:42"
    write_json_file(folder / "canvas_cache.json", [{
        "id": canonical, "title": "平台事项", "due_ts": "2099-01-01", "remote_status": "pending",
    }])
    platform_sync.mark_disconnected("alice", "canvas", True)
    legacy = client.get("/api/canvas/todos?cache_only=1").get_json()["data"][0]
    assert legacy["id"] == canonical and "canonical_ref" not in legacy
    web = client.get("/api/bootstrap").get_json()["platforms"]["canvas"]["data"][0]
    assert web["id"] == legacy["id"] and web["canonical_ref"] == canonical
    day = client.get("/api/agenda?start=2099-01-01&end=2099-01-01").get_json()["days"][0]
    deadline = day["deadlines"][0]
    assert deadline["action_ref"] == f"canvas:{canonical}"
    assert deadline["canonical_ref"] == canonical
    for ref in (deadline["action_ref"], canonical):
        assert client.get(f"/api/actions/{ref}").get_json()["action"]["canonical_ref"] == canonical

    token = issue(client, headers, mode="academic_collaborate")["token"]
    cursor = tool(client, token, "list_changes").get_json()["cursor"]
    response = tool(client, token, "update_assignment", {"id": canonical, "status": "completed"})
    assert response.status_code == 200
    event = tool(client, token, "list_changes", {"cursor": cursor}).get_json()["events"][-1]
    assert event["entity_id"] == "platform:canvas:assignment:42"
    assert event["canonical_ref"] == canonical
    assert tool(client, token, "get_task", {"id": event["canonical_ref"]}).get_json()["status"] == "completed"


def test_personal_reference_survives_moving_to_a_track(workspace):
    client, headers = workspace
    token = issue(client, headers, mode="full_collaborate")["token"]
    cursor = tool(client, token, "list_changes").get_json()["cursor"]
    todo = client.post("/api/custom/todos", headers=headers, json={"text": "待办"}).get_json()["todo"]
    ref = todo["canonical_ref"]
    track = project_store.create_track("alice", {"name": "主线"})
    response = client.put(f"/api/actions/{ref}", headers=headers, json={"track_id": track["id"], "highlighted": True})
    assert response.get_json()["action"]["canonical_ref"] == ref
    step = client.get("/api/projects/todos").get_json()["items"][0]
    assert step["canonical_ref"] == ref
    assert tool(client, token, "get_task", {"id": ref}).get_json()["canonical_ref"] == ref
    events = tool(client, token, "list_changes", {"cursor": cursor}).get_json()["events"]
    events = [event for event in events if event["entity_type"] == "custom_todo"]
    assert len(events) == 2
    assert all(e["entity_id"] == f"custom:{todo['id']}" and e["canonical_ref"] == ref for e in events)


def test_browser_opens_platform_action_after_bootstrap_fallback(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    username = "legacyplatform"
    register_dashboard_user(page, live_app, username)
    ref = "canvas:assignment:101"
    write_json_file(user_paths.user_dir(username) / "canvas_cache.json", [{
        "id": ref, "title": "Canvas seeded", "due_ts": "2099-07-10T00:00:00+08:00",
    }])
    page.route("**/api/bootstrap?*", lambda route: route.fulfill(status=503))
    with page.expect_response("**/api/canvas/todos") as response:
        page.reload()
    assert "canonical_ref" not in response.value.json()["data"][0]
    row = page.locator(".todo-row-wrap").filter(has_text="Canvas seeded")
    button = row.locator(".item-desktop-actions .btn-detail")
    expect(button).to_have_attribute("data-todo-detail", ref)
    button.click()
    expect(page.locator("#action-detail-title")).to_have_text("Canvas seeded")


def test_web_and_agent_conflicts_respect_ranges_skips_and_teaching_weeks(workspace):
    client, headers = workspace
    token = issue(client, headers, mode="full_collaborate")["token"]
    schedule_store.save_courses("alice", "学期", "2026-07-06", [{
        "name": "单双周课",
        "sessions": [{"weekday": 0, "weeks": [1, 2, 3], "parity": "odd", "start_time": "09:00", "end_time": "10:00"}],
    }], "2026-07-06T00:00:00Z")
    schedule_store.create_item("alice", "recurring", {
        "title": "已跳过的安排", "weekday": 0, "start_time": "09:00", "end_time": "10:00",
        "start_date": "2026-07-06", "end_date": "2026-07-13", "skipped_dates": ["2026-07-13"],
    })
    schedule_store.create_item("alice", "one_off", {
        "title": "七月单次安排", "date": "2026-07-27", "start_time": "09:00", "end_time": "10:00",
    })
    monday = {"title": "七月第二周", "date": "2026-07-13", "start_time": "09:15", "end_time": "09:45"}
    web = client.post("/api/schedule/one-off", headers=headers, json=monday).get_json()
    assert not web["overlap"]
    agent = tool(client, token, "upsert_schedule", {"kind": "one_off", "id": web["item"]["id"], **monday}).get_json()
    assert agent["conflicts"] == []
    september = {"title": "九月安排", "weekday": 0, "start_date": "2026-09-01", "end_date": "2026-09-30",
                 "start_time": "09:00", "end_time": "10:00"}
    web = client.post("/api/schedule/recurring", headers=headers, json=september).get_json()
    assert not web["overlap"]
    agent = tool(client, token, "upsert_schedule", {"kind": "recurring", "id": web["item"]["id"], **september}).get_json()
    assert agent["conflicts"] == []
    monday["date"] = "2026-07-20"
    monday["title"] = "第三周"
    web = client.post("/api/schedule/one-off", headers=headers, json=monday).get_json()
    assert web["overlap"]
    agent = tool(client, token, "upsert_schedule", {"kind": "one_off", "id": web["item"]["id"], **monday}).get_json()
    assert [c["title"] for c in agent["conflicts"]] == ["单双周课"]


def test_legacy_platform_deadlines_match_web_agenda_agent_and_subscription(workspace, monkeypatch):
    client, headers = workspace
    monkeypatch.setattr(app.settings, "APPLE_CALENDAR_ENABLED", True)
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "ketangpai_cache.json", {"items": [
        {"id": "all-day", "title": "全天", "due_ts": "2099-01-02T00:00:00", "due_date_only": True},
        {"id": "exact", "title": "精确零点", "due_ts": "2099-01-01T16:00:00Z"},
        {"id": "clear", "title": "清空截止", "due_ts": "2099-01-02", "due_date": "2099-01-02"},
    ]})
    write_json_file(folder / "ketangpai_state.json", {"overrides": {"clear": {"due_ts": None}}})
    platform_sync.record_result("alice", "ketangpai", ok=True, has_cache=True)
    web = {row["title"]: row for row in client.get("/api/ketangpai/todos?cache_only=1").get_json()["data"]}
    assert web["全天"]["deadline"] == {"day": "2099-01-02", "effective_at": "2099-01-02T23:59:59+08:00", "date_only": True}
    assert web["精确零点"]["deadline"] == {"day": "2099-01-01", "effective_at": "2099-01-01T23:59:59+08:00", "date_only": False}
    assert web["清空截止"]["deadline"] is None
    agenda = client.get("/api/agenda?start=2099-01-01&end=2099-01-02").get_json()
    assert [[row["title"] for row in day["deadlines"]] for day in agenda["days"]] == [["精确零点"], ["全天"]]
    token = issue(client, headers)["token"]
    agent = tool(client, token, "list_tasks", {"start": "2099-01-02", "end": "2099-01-02"}).get_json()["tasks"]
    assert [(row["title"], row["deadline"]) for row in agent] == [("全天", web["全天"]["deadline"])]
    subscription = client.get(f"/calendar/{apple_calendar.create_token('alice')}.ics?category=assignments").get_data(as_text=True)
    assert "DTSTART;VALUE=DATE:20990102" in subscription
    assert "DTEND;TZID=Asia/Shanghai:20990102T000000" in subscription
    assert "SUMMARY:清空截止" not in subscription


def test_browser_uses_shanghai_effective_time_with_foreign_timezone(live_app, browser):
    context = browser.new_context(timezone_id="America/Los_Angeles")
    page = context.new_page()
    register_dashboard_user(page, live_app, "deadlineprojection")
    page.wait_for_function("window.__bootstrapDone")
    values = page.evaluate("""() => {
        const midnight = {
          due_ts: '2026-07-10T00:00:00',
          due_str: '2026-07-09 23:59',
          deadline: {day: '2026-07-09', effective_at: '2026-07-09T23:59:59+08:00', date_only: false}
        };
        return [
          compactTodoDateLabel(midnight, '2026-07-09'),
          compactTodoDateLabel({due_ts: midnight.due_ts}, '2026-07-09'),
          compactTodoDateLabel({due_ts: '2026-07-09'}, '2026-07-09')
        ];
    }""")
    assert values == ["截止 今天 23:59", "截止 今天 23:59", "截止 今天"]
