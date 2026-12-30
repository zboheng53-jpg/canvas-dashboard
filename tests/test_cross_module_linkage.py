from services import workspace as workspace_service

"""Unit and API regression tests for cross-module linkage fixes (LINK-01 ~ LINK-09)."""
from datetime import date, timedelta
import json
import pytest

import agent_auth
import app as dashboard
import project_store
import recurring_todo_store
import schedule_store
import user_paths
import workspace_agenda
from test_agent_v2 import issue, tool


@pytest.fixture
def linkage_env(tmp_path, monkeypatch, isolated_data):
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


def test_link_03_recurring_occurrence_by_ref_contract(linkage_env):
    """LINK-03: get_occurrence_by_ref returns ref, editable, and status flags."""
    client, headers = linkage_env
    series = recurring_todo_store.create_series("alice", {
        "title": "每周阅读",
        "first_due_date": "2026-09-14",
        "interval_weeks": 1,
    })
    ref = f"recurring:{series['id']}:2026-09-14"
    occ = recurring_todo_store.get_occurrence_by_ref("alice", ref)
    assert occ is not None
    assert occ["ref"] == ref
    assert occ["action_ref"] == ref
    assert occ["editable"] is True
    assert occ["can_complete"] is True
    assert occ["done"] is False

    # Complete via API and check ref response
    res = client.get(f"/api/actions/{ref}")
    assert res.status_code == 200
    action = res.get_json()["action"]
    assert action["ref"] == ref
    assert action["title"] == "每周阅读"


def test_link_03_platform_action_uncomplete(linkage_env):
    """LINK-03: PUT /api/actions/<ref> with done: False uncompletes platform item."""
    c, h = linkage_env
    cache = user_paths.user_dir("alice") / "canvas_cache.json"
    cache.write_text(json.dumps([{"id": 88, "title": "期末论文", "course": "文学", "due_ts": "2026-09-20T23:59:00Z"}]), encoding="utf-8")
    ref = "canvas:88"

    # Complete
    res1 = c.put(f"/api/actions/{ref}", headers=h, json={"done": True})
    assert res1.status_code == 200
    assert c.get(f"/api/actions/{ref}").get_json()["action"]["done"] is True

    # Uncomplete
    res2 = c.put(f"/api/actions/{ref}", headers=h, json={"done": False})
    assert res2.status_code == 200
    assert c.get(f"/api/actions/{ref}").get_json()["action"]["done"] is False


def test_deleting_a_task_keeps_its_legacy_time_block(linkage_env):
    c, h = linkage_env
    todo = c.post("/api/custom/todos", headers=h, json={"text": "写周报", "due_date": "2026-09-14"}).get_json()["todo"]
    block = schedule_store.create_item("alice", "one_off", {
        "title": "写周报", "action_ref": todo["ref"], "date": "2026-09-14",
        "start_time": "10:00", "end_time": "11:00",
    })
    c.delete(f"/api/custom/todos/{todo['id']}", headers=h)
    day = c.get("/api/agenda?start=2026-09-14&end=2026-09-14").get_json()["days"][0]
    assert day["timed"][0]["id"] == block["id"] and not day["deadlines"]


def test_past_time_block_does_not_change_project_focus(linkage_env):
    c, h = linkage_env
    project = c.post("/api/projects", json={"name": "毕业设计"}, headers=h).get_json()["project"]
    task = project_store.create_task("alice", project["id"], {"name": "开题报告大纲"})
    before = c.get("/api/actions/focus").get_json()
    schedule_store.create_item("alice", "one_off", {
        "title": task["name"], "action_ref": f"project:{project['id']}:{task['id']}",
        "date": "2026-09-10", "start_time": "09:00", "end_time": "10:00",
    })
    assert c.get("/api/actions/focus").get_json() == before


def test_link_06_agent_todos_aligns_with_focus_today(linkage_env):
    """LINK-06: Today and the Agent list expose the same actionable work."""
    c, h = linkage_env

    p = c.post("/api/projects", json={"name": "考研复习"}, headers=h).get_json()["project"]
    c.post(f"/api/projects/{p['id']}/tasks", headers=h, json={
        "name": "背诵考研单词",
        "commitment": "growth",
        "highlighted": True,
    })

    today_item, = c.get("/api/projects/todos").get_json()["items"]
    assert today_item["title"] == "背诵考研单词"
    c.put("/api/agent/settings-v2", headers=h, json={"include_personal": True})
    token = issue(c, h)["token"]
    tasks = tool(c, token, "list_tasks", {"source": "custom"}).get_json()["tasks"]
    assert {(t["id"], t["title"]) for t in tasks} == {(today_item["canonical_ref"], today_item["title"])}


def test_schedule_and_task_keep_their_own_notes(linkage_env):
    c, h = linkage_env
    project = c.post("/api/projects", json={"name": "竞赛"}, headers=h).get_json()["project"]
    task = project_store.create_task("alice", project["id"], {"name": "撰写文档", "details": "参考比赛官网模板"})
    ref = f"project:{project['id']}:{task['id']}"
    block = schedule_store.create_item("alice", "one_off", {
        "title": task["name"], "action_ref": ref, "date": "2026-09-14",
        "start_time": "14:00", "end_time": "15:00", "details": "图书馆研讨室二楼",
    })
    day = c.get("/api/agenda?start=2026-09-14&end=2026-09-14").get_json()["days"][0]
    assert day["timed"][0]["details"] == block["details"]
    assert c.get(f"/api/actions/{ref}").get_json()["action"]["details"] == task["details"]
