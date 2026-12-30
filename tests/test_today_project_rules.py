"""Project visibility and next actions share dates, not platform classifications."""
from datetime import date, datetime, timedelta
from itertools import count

import pytest

import agent_auth
import app as dashboard
import project_store
import schedule_store
from routes import agent_v2 as agent_v2_routes
from routes import planning as planning_routes
from services import workspace as workspace_service
from test_action_workspace import create_project, workspace
from test_agent_v2 import issue, tool


pytestmark = [pytest.mark.now("2026-10-28T12:00:00+08:00"), pytest.mark.usefixtures("project_clock")]


@pytest.fixture
def project_clock(monkeypatch, test_now):
    """Keep all projections on one Shanghai day while writes get unique versions."""
    clock = {"now": test_now}
    ticks = count()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = clock["now"] + timedelta(microseconds=next(ticks))
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    class FixedDate(date):
        @classmethod
        def today(cls):
            return clock["now"].date()

    for module in (dashboard, workspace_service, planning_routes, agent_v2_routes, project_store):
        monkeypatch.setattr(module, "datetime", FixedDateTime)
    monkeypatch.setattr(project_store, "date", FixedDate)
    return clock


def _task(project, name, **fields):
    return project_store.create_task("alice", project["id"], {"name": name, **fields})


def _items(client):
    response = client.get("/api/projects/todos")
    assert response.status_code == 200
    return response.get_json()["items"]


def _ref(project, task):
    return f"project:{project['id']}:{task['id']}"


def _schedule(project, task, target="2026-10-28", hour="10:00", **fields):
    return schedule_store.create_item("alice", "one_off", {
        "title": task["name"], "action_ref": _ref(project, task),
        "date": target, "start_time": hour, "end_time": hour[:2] + ":30", **fields,
    })


def test_project_todo_admission_and_agent_list_keep_their_visibility_rules(workspace):
    client, headers = workspace
    project = create_project(client, headers)
    starred = _task(project, "今日聚焦", highlighted=True)
    due = _task(project, "今天截止", due_date="2026-10-28")
    recent = _task(project, "三天内截止", due_date="2026-10-31")
    overdue = _task(project, "真实逾期", due_date="2026-10-26")
    hidden = _task(project, "窗口以外", due_date="2026-11-01")
    _schedule(project, hidden)
    expected = {_ref(project, t) for t in (starred, due, recent, overdue)}
    assert {item["ref"] for item in _items(client)} == expected
    client.put("/api/agent/settings-v2", headers=headers, json={"include_personal": True})
    token = issue(client, headers)["token"]
    active_refs = {client.get(f"/api/actions/{ref}").get_json()["action"]["canonical_ref"]
                   for ref in expected | {_ref(project, hidden)}}
    agent_items = tool(client, token, "list_tasks", {"source": "custom"}).get_json()["tasks"]
    assert {item["id"] for item in agent_items} == active_refs

    assert client.post(f"/api/projects/{project['id']}/archive", headers=headers).status_code == 200
    assert _items(client) == []
    assert tool(client, token, "list_tasks", {"source": "custom"}).get_json()["tasks"] == []


@pytest.mark.parametrize("future_kind", ["one_off", "recurring", "far_future"])
def test_future_arrangements_do_not_change_starred_task_admission(workspace, project_clock, future_kind):
    client, headers = workspace
    project = create_project(client, headers)
    task = _task(project, "补做期中练习", highlighted=True, due_date="2026-11-04")
    if future_kind == "recurring":
        schedule_store.create_item("alice", "recurring", {
            "title": task["name"], "action_ref": _ref(project, task), "weekday": 3,
            "start_date": "2026-10-29", "start_time": "18:00", "end_time": "18:30",
        })
    else:
        _schedule(project, task, "2026-11-25" if future_kind == "far_future" else "2026-10-29")
    for _ in range(2):
        assert [item["task_id"] for item in _items(client)] == [task["id"]]
        project_clock["now"] += timedelta(days=1)
    project_store.update_task("alice", project["id"], task["id"], {"highlighted": False})
    assert _items(client) == []


def test_legacy_completed_blocks_do_not_complete_or_hide_missed_step(workspace):
    client, headers = workspace
    project = create_project(client, headers)
    missed = _task(project, "已加星的任务", highlighted=True)
    scheduled_only = _task(project, "没有计划日期的练习")
    for task in (missed, scheduled_only):
        _schedule(project, task, occurrence_done=True)
        assert client.get(f"/api/actions/{_ref(project, task)}").get_json()["action"]["done"] is False
    assert [item["task_id"] for item in _items(client)] == [missed["id"]]
    assert _items(client)[0]["flagged"]
    project_store.update_task("alice", project["id"], missed["id"], {"done": True})
    assert _items(client)[0]["done"]


def test_future_calendar_actions_survive_todo_filter_and_inactive_project_drops_out(workspace):
    client, headers = workspace
    project = create_project(client, headers)
    future_plan = _task(project, "未来练习", planned_on="2026-11-04", commitment="growth")
    future_due = _task(project, "未来提交", due_date="2026-11-05", commitment="obligation")
    assert _items(client) == []
    calendar = project_store.calendar_items("alice")
    assert {item["uid"] for item in calendar} == {
        f"project-task-{project['id']}-{task['id']}@canvas-dashboard" for task in (future_due,)
    }
    for task in (future_plan, future_due):
        assert client.get(f"/api/actions/{_ref(project, task)}").status_code == 200
    project_store.update_task("alice", project["id"], future_plan["id"], {"highlighted": True})
    assert len(_items(client)) == 1
    project_store.archive_project("alice", project["id"])
    assert _items(client) == [] and project_store.calendar_items("alice") == []
    assert len(project_store.load_projects("alice")[0]["tasks"]) == 2


def test_project_substeps_use_the_workspace_contract_and_do_not_complete_task(workspace):
    client, headers = workspace
    project = create_project(client, headers)
    parent = _task(project, "父任务", highlighted=True)
    url = f"/api/actions/{_ref(project, parent)}"
    steps = [{"id": 1, "text": "准备讲义", "due_date": "2026-10-30", "done": True}]
    saved = client.put(url, headers=headers, json={"subtasks": steps, "expected_updated_at": parent["updated_at"]})
    assert saved.status_code == 200
    assert saved.get_json()["action"]["subtasks"] == steps
    assert not saved.get_json()["action"]["done"]
    assert _items(client)[0]["subtasks"] == steps
    assert client.put(url, headers=headers, json={"subtasks": [], "expected_updated_at": parent["updated_at"]}).status_code == 409
