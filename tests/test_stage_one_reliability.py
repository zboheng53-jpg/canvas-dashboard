from datetime import date, timedelta
from unittest.mock import Mock

import pytest
from playwright.sync_api import expect

import agent_ledger
import app
import apple_calendar
import canvas_auth
import db
import external_subtasks
import ketangpai_client
import platform_state
import platform_sync
import project_store
import recurring_todo_store
import schedule_store
import user_paths
import zhihuishu_browser
from platforms.base import merge_platform_items_with_retention
from services import academic
from services import workspace as workspace_service
from storage import write_json_file, read_json_file
from test_action_workspace import workspace
from test_agent_v2 import issue, tool
from test_frontend_playwright import register_dashboard_user


@pytest.mark.parametrize("mode", ["read", "academic_collaborate", "full_collaborate"])
def test_agent_change_visibility_and_cursor_match_permissions(workspace, mode):
    client, headers = workspace
    token = issue(client, headers, mode=mode)["token"]
    cursor = tool(client, token, "list_changes").get_json()["cursor"]
    for kind in ("custom_todo", "schedule_item", "track", "tag", "recurring_todo"):
        agent_ledger.record_entity_event("alice", kind, "created", 1, {"title": "个人样例"})
    agent_ledger.record_entity_event("alice", "timetable", "updated", "courses", {"course_count": 1})
    page = tool(client, token, "list_changes", {"cursor": cursor, "limit": 1}).get_json()
    if mode == "full_collaborate":
        assert page["events"][0]["entity_type"] == "custom_todo"
        assert page["has_more"]
    else:
        assert [event["entity_type"] for event in page["events"]] == ["timetable"]
        assert not page["has_more"]
        client.put("/api/agent/settings-v2", headers=headers, json={"include_personal": True})
        visible = tool(client, token, "list_changes", {"cursor": cursor}).get_json()["events"]
        assert "custom_todo" in {event["entity_type"] for event in visible}
    if mode != "full_collaborate":
        client.put("/api/agent/settings-v2", headers=headers, json={"include_personal": False})
        baseline = tool(client, token, "list_changes").get_json()["cursor"]
        agent_ledger.record_entity_event("alice", "custom_todo", "updated", 1)
        advance = tool(client, token, "list_changes", {"cursor": baseline}).get_json()
        assert not advance["events"] and not advance["has_changes"] and not advance["has_more"]
        assert advance["cursor"] != baseline


def _legacy_project(project_id, titles):
    return {"id": project_id, "name": f"主线 {project_id}", "tasks": [
        {"id": n, "name": title, "highlighted": True} for n, title in enumerate(titles, 1)
    ]}


def test_migrated_steps_have_distinct_write_targets(workspace):
    client, headers = workspace
    client.post("/api/custom/todos", headers=headers, json={"text": "原有个人待办"})
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "projects.json", {"version": 3, "projects": [_legacy_project(1, ["第一步", "第二步"])]})
    rows = {item["title"]: item for item in client.get("/api/projects/todos").get_json()["items"]}
    assert rows["第一步"]["todo_id"] == rows["第二步"]["task_id"]
    assert client.put("/api/projects/1/tasks/2", headers=headers, json={"done": True}).status_code == 200
    assert [todo["text"] for todo in read_json_file(folder / "custom_todos.json", []) if todo["done"]] == ["第二步"]
    canonical = rows["第一步"]["alt_ref"]
    assert client.get(f"/api/actions/{canonical}").get_json()["action"]["ref"] == canonical
    assert client.put(f"/api/actions/{canonical}", headers=headers, json={"title": "改名第一步"}).status_code == 200
    row = client.post("/api/projects/1/tasks", headers=headers, json={"name": "新增步骤"}).get_json()["task"]
    assert row["legacy_ref"] not in {item["legacy_ref"] for item in rows.values()}


def test_ambiguous_old_step_reference_requires_internal_identity(workspace):
    client, headers = workspace
    track = project_store.create_track("alice", {"name": "主线"})
    first = project_store.create_task("alice", track["id"], {"name": "保留"})
    second = project_store.create_task("alice", track["id"], {"name": "编辑"})
    path = user_paths.user_dir("alice") / "custom_todos.json"
    todos = read_json_file(path, [])
    todos[1]["legacy_ref"] = first["legacy_ref"]
    write_json_file(path, todos)
    endpoint = f"/api/projects/{track['id']}/tasks"
    assert client.delete(f"{endpoint}/{first['id']}", headers=headers).status_code == 409
    assert client.get(f"/api/actions/{first['legacy_ref']}").status_code == 409
    changed = client.put(f"{endpoint}/{second['id']}?by=todo_id", headers=headers, json={"done": True})
    assert changed.get_json()["task"]["name"] == "编辑"
    assert [t["text"] for t in read_json_file(path, []) if t["done"]] == ["编辑"]


def test_project_upgrade_preserves_wrong_shape_todos(workspace):
    client, _ = workspace
    folder = user_paths.user_dir("alice")
    projects = folder / "projects.json"
    todos = folder / "custom_todos.json"
    write_json_file(projects, {"version": 3, "projects": [_legacy_project(1, ["第一步"])]})
    write_json_file(todos, {"unexpected": "keep this"})
    before = [path.read_bytes() for path in (projects, todos)]
    assert client.get("/api/projects/todos").status_code == 503
    assert [path.read_bytes() for path in (projects, todos)] == before


def test_subscription_uses_each_sources_recorded_eligibility(workspace, monkeypatch):
    client, _ = workspace
    monkeypatch.setattr(app.settings, "APPLE_CALENDAR_ENABLED", True)
    url = f"/calendar/{apple_calendar.create_token('alice')}.ics"
    folder = user_paths.user_dir("alice")
    due = (app.datetime.now(app.CST).date() + timedelta(days=2)).isoformat()
    write_json_file(folder / "canvas_cache.json", [{"id": "canvas:assignment:1", "title": "上游样例", "due_ts": due}])
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=True)
    for category in ("all", "assignments", "courses", "projects", "schedule"):
        result = client.get(url, query_string={"category": category})
        assert result.status_code == 200
        assert ("上游样例" in result.get_data(as_text=True)) == (category in ("all", "assignments"))
    platform_sync.mark_disconnected("alice", "canvas", True)
    platform_sync.mark_connected("alice", "canvas")
    assert "上游样例" not in client.get(url).get_data(as_text=True)
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=True)
    assert "上游样例" in client.get(url).get_data(as_text=True)


def test_clear_platform_data_affects_only_selected_source(workspace):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    for source in ("zhihuishu", "canvas"):
        external_subtasks.save_subtasks("alice", source, "item", [{"id": 1, "text": "步骤"}])
    write_json_file(folder / "zhihuishu_api_meta.json", {"fixture": True})
    response = client.delete("/api/platform/zhihuishu/data", headers=headers)
    assert response.status_code == 200
    assert not (folder / "zhihuishu_api_meta.json").exists()
    assert external_subtasks.load_subtasks("alice", "zhihuishu", "item") == []
    assert external_subtasks.load_subtasks("alice", "canvas", "item")[0]["text"] == "步骤"


def test_clear_platform_preflights_files_before_revoking(workspace):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    platform_sync.mark_connected("alice", "canvas")
    path = folder / "canvas_cache.json"
    path.write_bytes(b"{")
    assert client.delete("/api/platform/canvas/data", headers=headers).status_code == 503
    assert platform_sync.get("alice", "canvas")["connection_state"] == "connected"
    assert path.read_bytes() == b"{"


def test_clear_completed_matches_resolved_platform_status(workspace):
    client, headers = workspace
    rows = [
        {"id": "ignored", "title": "收起", "remote_status": "pending"},
        {"id": "local", "title": "本地完成", "remote_status": "pending"},
        {"id": "remote", "title": "上游确认", "remote_status": "submitted"},
        {"id": "reopened", "title": "重新跟踪", "remote_status": "submitted"},
    ]
    write_json_file(user_paths.user_dir("alice") / "ketangpai_cache.json", {"items": rows})
    for action, raw_id in (("hide", "ignored"), ("complete", "local"), ("uncomplete", "reopened")):
        ketangpai_client.update_state("alice", action, raw_id)
    summary = client.post("/api/todos/completed/clear", headers=headers).get_json()
    assert summary["archived_platform_count"] == 2
    visible = client.get("/api/ketangpai/todos?cache_only=1").get_json()
    assert {row["id"] for row in visible["data"]} == {"ignored", "reopened"}
    assert visible["hidden"] == ["ignored"]


def test_canvas_id_migration_moves_extended_state(isolated_data):
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "canvas_cache.json", [{"id": 7, "title": "旧项", "url": "/assignments/9"}])
    write_json_file(folder / "canvas_state.json", {
        "reopened": ["7"], "notes": {"7": "备注"},
        "tracking": {"7": {"tracking_state": "someday"}},
        "completed_items": {"7": {"id": 7, "title": "快照"}},
    })
    canonical = canvas_auth.cached_items("alice")[0]["id"]
    state = canvas_auth.load_state("alice")
    assert state["reopened"] == [canonical]
    assert state["notes"] == {canonical: "备注"}
    assert state["tracking"][canonical]["tracking_state"] == "someday"
    assert state["completed_items"][canonical]["id"] == canonical


def test_recurring_exceptions_in_single_day_agenda(workspace):
    client, _ = workspace
    day = date(2026, 7, 9)
    orig = (day + timedelta(days=7)).isoformat()
    series = recurring_todo_store.create_series("alice", {"title": "每周阅读", "first_due_date": orig})
    recurring_todo_store.update_occurrence("alice", series["id"], orig, {"due_date": day.isoformat()})
    params = {"start": day.isoformat(), "end": day.isoformat()}
    data = client.get("/api/agenda", query_string=params).get_json()
    assert [item["original_due_date"] for item in data["days"][0]["deadlines"]] == [orig]
    recurring_todo_store.skip_occurrence("alice", series["id"], orig)
    data = client.get("/api/agenda", query_string=params).get_json()
    assert not data["days"][0]["deadlines"]
    assert not data["unscheduled"]


def test_date_bounded_course_matches_agenda_and_calendar(workspace):
    client, _ = workspace
    start = "2026-07-06"
    end = "2026-07-12"
    schedule_store.save_courses("alice", "测试", start, [{
        "name": "周一实验",
        "sessions": [
            {"weekday": 0, "start_time": "09:00", "end_time": "10:00", "date_start": start, "date_end": end},
            {"weekday": None, "start_time": "14:00", "end_time": "15:00", "date_start": "2026-07-09", "date_end": "2026-07-10"},
        ],
    }], "2026-07-06T08:00:00+08:00")
    days = client.get("/api/agenda", query_string={"start": start, "end": end}).get_json()["days"]
    events = workspace_service._calendar_items("alice", "courses")
    assert [day["date"] for day in days if day["timed"]] == ["2026-07-06", "2026-07-09", "2026-07-10"]
    assert [event["start_dt"][:10] for event in events] == ["2026-07-06", "2026-07-09", "2026-07-10"]


def test_platform_retention_respects_observation_time_and_local_deadline():
    now = app.datetime.fromisoformat("2026-07-09T12:00:00+08:00")
    remote = [
        {"id": "undated", "last_seen_at": "2026-07-08T12:00:00+08:00"},
        {"id": "extended", "due_ts": "2026-01-01", "remote_status": "pending"},
        {"id": "old", "last_seen_at": "2026-01-01T00:00:00+08:00"},
    ]
    local = platform_state.state_to_retention_map({"overrides": {"extended": {"due_ts": "2026-07-14"}}})
    retained = merge_platform_items_with_retention(remote, [], local, now)
    assert [row["id"] for row in retained] == ["undated", "extended"]


def test_zhihuishu_partial_course_keeps_full_success_separate():
    fake = Mock()
    empty = Mock(status_code=200)
    empty.json.return_value = {"code": 200, "data": []}
    fake.get.side_effect = [TimeoutError("fixture"), empty, empty, empty]
    result = zhihuishu_browser.fetch_assignments_via_api(
        {"fixture": "dummy"},
        [{"course": "课程甲"}, {"course": "课程乙"}],
        session=fake,
    )
    assert result.ok and result.partial
    assert result.failed_courses == ["课程甲"]
    assert result.succeeded_courses == ["课程乙"]


def test_sqlite_schema_only_requires_actual_import(tmp_path):
    db.get_connection(tmp_path)
    db.close_all_connections(tmp_path)
    write_json_file(tmp_path / "users.json", {"alice": {"account_id": "sample", "status": "active"}})
    folder = tmp_path / "users" / "alice"
    write_json_file(folder / "ketangpai_state.json", {"reopened": ["sample"]})
    write_json_file(folder / "agent_changes.json", {"events": []})
    write_json_file(folder / "agent_snapshots.json", {"ketangpai": {"items": {"sample": {"title": "测试"}}}})
    try:
        result = db.migrate_json_to_sqlite(tmp_path)
        assert result.status == "migrated" and result.counts["users"] == 1
        conn = db.get_connection(tmp_path)
        assert conn.execute("SELECT local_completion FROM platform_item_states").fetchone()[0] == "reopened"
        assert "sample" in conn.execute("SELECT snapshots_json FROM ledger_meta").fetchone()[0]
    finally:
        db.close_all_connections(tmp_path)


def test_bootstrap_validator_accounts_for_academic_config(workspace):
    client, _ = workspace
    response = client.get("/api/bootstrap")
    write_json_file(academic._TERM_CONFIG_FILE, {"term_label": "更新学期", "term_start": "2026-07-06"})
    changed = client.get("/api/bootstrap", headers={"If-None-Match": response.headers["ETag"]})
    assert changed.status_code == 200
    assert changed.get_json()["term"]["term"] == "更新学期"


@pytest.mark.parametrize("width", [1440, 390])
def test_browser_keeps_local_tasks_on_failed_read_and_renders_both_migrated_steps(live_app, browser, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    username = "stageone"
    register_dashboard_user(page, live_app, username)
    folder = user_paths.user_dir(username)
    write_json_file(folder / "custom_todos.json", [{"id": 1, "text": "保留个人事项", "done": False}])
    write_json_file(folder / "projects.json", {"version": 3, "projects": [
        _legacy_project(1, ["独立第一步"]), _legacy_project(2, ["独立第二步"]),
    ]})
    page.reload()
    todos = page.locator("#todo-list")
    for title in ("保留个人事项", "独立第一步", "独立第二步"):
        expect(todos.get_by_text(title, exact=True)).to_be_visible()

    route = "**/api/custom/todos"
    page.route(route, lambda request: request.fulfill(status=503, json={"ok": False, "error": "样例错误"}))
    page.evaluate("() => fetchCustomTodos()")
    expect(page.locator("#list-updated")).to_contain_text("未同步")
    expect(todos.get_by_text("保留个人事项", exact=True)).to_be_visible()
    page.unroute(route)
    page.evaluate("() => fetchCustomTodos()")
    expect(page.locator("#list-updated")).to_be_hidden()
