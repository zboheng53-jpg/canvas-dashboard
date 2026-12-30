from services import workspace as workspace_service

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
import app as dashboard
import agent_auth
import project_store
import schedule_store
import user_paths


@pytest.fixture
def workspace(tmp_path, monkeypatch, isolated_data):
    agent_auth.auth.register("alice", "password1")
    monkeypatch.setattr(user_paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard, "user_dir", user_paths.user_dir)
    monkeypatch.setattr(workspace_service, "user_dir", user_paths.user_dir)
    monkeypatch.setattr(agent_auth, "user_dir", user_paths.user_dir)
    monkeypatch.setattr(agent_auth, "DATA_DIR", tmp_path)
    dashboard.app.config.update(TESTING=True)
    client = dashboard.app.test_client()
    with client.session_transaction() as session:
        session.update(username="alice", _csrf_token="csrf")
    headers = {"X-CSRF-Token": "csrf"}
    return client, headers


def create_project(client, headers):
    return client.post("/api/projects", json={"name": "英语提升"}, headers=headers).get_json()["project"]


def test_old_plan_is_migrated_to_a_note_without_becoming_a_deadline(workspace):
    c, h = workspace
    project = create_project(c, h)
    today = workspace_service.datetime.now(workspace_service.CST).date().isoformat()
    task = c.post(f"/api/projects/{project['id']}/tasks", headers=h, json={
        "name": "练习听力", "planned_on": today, "details": "先听音频。",
    }).get_json()["task"]
    assert task["details"] == f"先听音频。\n\n原计划日期：{today}"
    assert task["due_date"] is None and "planned_on" not in task
    assert not c.get("/api/projects/todos").get_json()["items"]
    path = f"/api/actions/project:{project['id']}:{task['id']}"
    assert c.put(path, headers=h, json={"highlighted": True}).status_code == 200
    assert [item["title"] for item in c.get("/api/projects/todos").get_json()["items"]] == ["练习听力"]


def test_legacy_schedule_survives_task_changes_and_can_be_edited_independently(workspace):
    c, h = workspace
    project = create_project(c, h)
    task = project_store.create_task("alice", project["id"], {"name": "练习听力", "planned_on": "2026-09-14"})
    ref = f"project:{project['id']}:{task['id']}"
    item = schedule_store.create_item("alice", "one_off", {
        "title": task["name"], "action_ref": ref, "occurrence_done": True,
        "date": "2026-09-14", "start_time": "19:00", "end_time": "19:25",
    })
    path = user_paths.user_dir("alice") / "schedule_items.json"
    before = path.read_bytes()
    calendar_url = "/api/agenda?start=2026-09-14&end=2026-09-14"
    c.put(f"/api/actions/{ref}", json={"title": "复习听力错题"}, headers=h)
    day = c.get(calendar_url).get_json()["days"][0]
    assert not day["planned"]
    assert c.get(f"/api/actions/{ref}").get_json()["action"]["title"] == "复习听力错题"
    assert day["timed"][0]["title"] == "练习听力"
    assert "action_ref" not in day["timed"][0] and "occurrence_done" not in day["timed"][0]
    assert path.read_bytes() == before

    c.put(f"/api/actions/{ref}", json={"done": True}, headers=h)
    url = f"/api/schedule/one-off/{item['id']}"
    updated = c.put(url, json={"title": "图书馆练习", "expected_updated_at": item["updated_at"]}, headers=h)
    assert updated.status_code == 200
    assert updated.get_json()["item"]["title"] == "图书馆练习"
    raw_item = json.loads(path.read_bytes())["one_off"][0]
    assert raw_item["action_ref"] == ref and raw_item["occurrence_done"] is True
    c.delete(url, headers=h)
    assert c.get(f"/api/actions/{ref}").get_json()["action"]["done"] is True


def test_schedule_completion_is_retired_and_weekly_time_blocks_remain(workspace):
    c, h = workspace
    item = c.post("/api/schedule/recurring", json={
        "title": "每周听力练习", "weekday": 0, "start_date": "2026-09-14", "end_date": "2026-09-28",
        "start_time": "19:00", "end_time": "19:25",
    }, headers=h).get_json()["item"]
    path = user_paths.user_dir("alice") / "schedule_items.json"
    before = path.read_bytes()
    suffix = f"/schedule/recurring/{item['id']}/occurrence"
    payload = {"date": "2026-09-14", "done": True}
    assert c.put("/api" + suffix, json=payload, headers=h).status_code == 410
    assert path.read_bytes() == before
    days = c.get("/api/agenda?start=2026-09-14&end=2026-09-21").get_json()["days"]
    for day in (days[0], days[7]):
        assert day["timed"][0]["title"] == "每周听力练习"
        assert "occurrence_done" not in day["timed"][0]


def test_legacy_title_and_due_are_preserved_until_explicit_edit(workspace):
    c, h = workspace
    path = user_paths.user_dir("alice") / "projects.json"
    long_title = "听力练习及具体步骤与完成标准；" * 8
    today = workspace_service.datetime.now(workspace_service.CST).date()
    tomorrow = (today + timedelta(days=1)).isoformat()
    path.write_text(json.dumps({"version": 2, "projects": [{"id": 1, "name": "英语", "tasks": [{"id": 7, "name": long_title, "due_date": today.isoformat()}]}]}, ensure_ascii=False), encoding="utf-8")
    action = c.get("/api/actions/project:1:7").get_json()["action"]
    assert "commitment" not in action
    assert c.get("/api/projects/todos").get_json()["count"] == 1
    c.put("/api/actions/project:1:7", json={"title": "完成听力练习", "details": long_title, "commitment": "growth", "planned_on": tomorrow, "due_date": None}, headers=h)
    action = c.get("/api/actions/project:1:7").get_json()["action"]
    assert action["original_name"] == long_title and action["task_id"] == 7 and action["legacy_ref"] == "project:1:7"
    assert action["due_date"] is None and f"原计划日期：{tomorrow}" in action["details"]
    assert c.get("/api/projects/todos").get_json()["count"] == 0


def test_idempotency_versions_and_deleted_ids_do_not_rebind(workspace):
    c, h = workspace
    p = create_project(c, h)
    payload = {"name": "练习听力", "request_id": "listen-1"}
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: project_store.create_task("alice", p["id"], payload), range(2)))
    assert results[0]["id"] == results[1]["id"]
    url = f"/api/projects/{p['id']}/tasks"
    assert c.post(url, json={**payload, "name": "不同内容"}, headers=h).status_code == 409
    task = results[0]; ref = f"project:{p['id']}:{task['id']}"
    assert c.put(f"/api/actions/{ref}", json={"details": "新说明", "expected_updated_at": task["updated_at"]}, headers=h).status_code == 200
    assert c.put(f"/api/actions/{ref}", json={"details": "旧对话", "expected_updated_at": task["updated_at"]}, headers=h).status_code == 409
    c.delete(f"{url}/{task['id']}", headers=h)
    newer = c.post(url, json={"name": "新的行动"}, headers=h).get_json()["task"]
    assert newer["id"] > task["id"]
    assert c.get(f"/api/actions/{ref}").status_code == 404


def test_agent_uses_same_actions_aggregate_and_account_boundary(workspace):
    c, h = workspace
    token = agent_auth.create_token("alice", scopes=["read"], protocol=2)
    bearer = {"Authorization": f"Bearer {token}"}
    p = create_project(c, h)
    res = c.post(f"/api/projects/{p['id']}/tasks", headers=h, json={"name": "完成听力练习", "highlighted": True, "request_id": "agent-task"})
    assert res.status_code == 200
    task = res.get_json()["task"]
    ref = f"project:{p['id']}:{task['id']}"
    assert c.get(f"/api/actions/{ref}").get_json()["action"]["title"] == "完成听力练习"
    today_items = c.get("/api/projects/todos").get_json()["items"]
    assert [item["ref"] for item in today_items] == [ref]
    assert today_items[0]["due_date"] is None
    assert c.post("/api/custom/todos", headers=h, json={"text": "日常准备"}).status_code == 200
    assert c.put("/api/agent/settings-v2", headers=h, json={"include_personal": True}).status_code == 200
    v2_tasks = c.post("/api/agent/v2/tools/list_tasks", headers=bearer, json={}).get_json()
    assert v2_tasks["total"] == 2
    assert {"日常准备", "完成听力练习"} == {t["title"] for t in v2_tasks["tasks"]}
    with c.session_transaction() as sess:
        sess["username"] = "bob"
    assert c.get(f"/api/actions/{ref}").status_code == 404
    assert c.post("/api/agent/v2/tools/get_overview", json={}).status_code == 401


def test_bad_titles_dates_and_references_do_not_write(workspace):
    c, h = workspace
    p = create_project(c, h)
    url = f"/api/projects/{p['id']}/tasks"
    assert c.post(url, headers=h, json={"name": "文" * 41}).status_code == 400
    assert c.post(url, headers=h, json={"name": "听力", "planned_on": "2026-02-30"}).status_code == 400
    assert c.post(url, headers=h, json={"name": ["听力"]}).status_code == 400
    assert project_store.load_projects("alice")[0]["tasks"] == []
    assert c.post("/api/schedule/one-off", headers=h, json={"action_ref": "project:99:99", "date": "2026-09-14", "start_time": "25:00", "end_time": "26:00"}).status_code == 400
    assert c.get("/api/agenda?start=2026-09-30&end=2026-09-01").status_code == 400


def test_legacy_weekly_exception_survives_without_creating_new_exceptions(workspace):
    c, h = workspace
    recurring = schedule_store.create_item("alice", "recurring", {
        "title": "每周讨论", "weekday": 0, "start_date": "2026-09-14", "end_date": "2026-09-21",
        "start_time": "19:00", "end_time": "20:00", "skipped_dates": ["2026-09-14"],
        "completed_dates": ["2026-09-21"],
    })
    replacement = schedule_store.create_item("alice", "one_off", {
        "title": "改到周二讨论", "date": "2026-09-15", "start_time": "20:00", "end_time": "21:00",
        "occurrence_done": True,
    })
    path = user_paths.user_dir("alice") / "schedule_items.json"
    before = path.read_bytes()
    url = f"/api/schedule/recurring/{recurring['id']}/exception"
    assert c.post(url, headers=h, json={"date": "2026-09-21", "cancel": True}).status_code == 410
    assert path.read_bytes() == before

    days = c.get("/api/agenda?start=2026-09-14&end=2026-09-21").get_json()["days"]
    assert not days[0]["timed"]
    assert days[1]["timed"][0]["id"] == replacement["id"]
    assert days[7]["timed"][0]["id"] == recurring["id"]
    events = workspace_service._calendar_items("alice", category="schedule")
    assert {event["title"] for event in events} == {"改到周二讨论", "每周讨论"}


def test_schedule_partial_edit_preserves_standalone_request_id_and_checks_version(workspace):
    c, h = workspace
    payload = {"title": "听力", "date": "2026-09-14", "start_time": "19:00", "end_time": "19:25", "request_id": "block-1"}
    collection = "/api/schedule/one-off"
    item = c.post(collection, headers=h, json=payload).get_json()["item"]
    url = f"{collection}/{item['id']}"
    changes = {"start_time": "19:05", "expected_updated_at": item["updated_at"]}
    result = c.put(url, headers=h, json=changes)
    assert result.status_code == 200
    assert result.get_json()["item"]["title"] == "听力"
    assert c.put(url, headers=h, json=changes).status_code == 409
    assert c.post(collection, headers=h, json=payload).get_json()["item"]["id"] == item["id"]
    assert c.post(collection, headers=h, json={**payload, "title": "不同事项"}).status_code == 409


def test_platform_deadline_uses_shanghai_day_and_preserves_cache(workspace):
    c, h = workspace
    cache = user_paths.user_dir("alice") / "canvas_cache.json"
    raw = [{"id": "canvas:assignment:42", "title": "学校原始作业标题", "course": "自动控制", "due_ts": "2026-09-14T18:30:00Z", "url": "https://school.example/task/42"}]
    cache.write_text(json.dumps(raw), encoding="utf-8")
    before = cache.read_bytes()
    day = c.get("/api/agenda?start=2026-09-15&end=2026-09-15").get_json()["days"][0]
    assert day["deadlines"][0]["deadline_time"] == "02:30"
    assert day["deadlines"][0]["action_ref"] == "canvas:canvas:assignment:42"
    assert c.put("/api/actions/canvas:canvas:assignment:42", headers=h, json={"done": True}).status_code == 200
    assert c.get("/api/actions/canvas:canvas:assignment:42").get_json()["action"]["done"] is True
    day_after = c.get("/api/agenda?start=2026-09-15&end=2026-09-15").get_json()["days"][0]
    assert day_after["deadlines"][0]["done"] is True
    assert cache.read_bytes() == before
