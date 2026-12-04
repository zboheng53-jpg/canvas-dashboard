from services import workspace as workspace_service
import web_common
"""Project focus and reversible cleanup share the production stores and API."""
from datetime import timedelta
from unittest.mock import Mock
import json
import pytest
import app as dashboard
import project_store
import schedule_store
import agent_mcp
from test_action_workspace import workspace, create_project


def task(project, name="练习听力", **fields):
    return project_store.create_task("alice", project["id"], {"name": name, **fields})


def test_focus_deduplicates_today_deadline_and_star(workspace):
    c, h = workspace
    p = create_project(c, h)
    day = dashboard.datetime.now(web_common.CST).date()
    selected = task(p, due_date=day.isoformat(), highlighted=True)
    ref = f"project:{p['id']}:{selected['id']}"
    task(p, "旧计划", planned_on=(day - timedelta(days=1)).isoformat())
    overdue = task(p, "真实截止", due_date=(day - timedelta(days=1)).isoformat())
    data = c.get("/api/actions/focus").get_json()
    assert [entry["ref"] for entry in data["today"]] == [ref]
    assert [entry["task_id"] for entry in data["overdue"]] == [overdue["id"]]
    c.put(f"/api/actions/{ref}", json={"done": True}, headers=h)
    assert not c.get("/api/actions/focus").get_json()["today"]


def test_focus_candidates_do_not_depend_on_recurring_time_blocks(workspace):
    c, h = workspace
    p = create_project(c, h)
    day = dashboard.datetime.now(web_common.CST).date()
    a = task(p, is_next_action=True)
    ref = f"project:{p['id']}:{a['id']}"
    assert not c.get("/api/actions/focus").get_json()["today"]
    schedule_store.create_item("alice", "recurring", {"title": a["name"], "action_ref": ref, "weekday": day.weekday(), "start_date": day.isoformat(), "end_date": (day+timedelta(days=14)).isoformat(), "start_time": "19:00", "end_time": "19:30"})
    data = c.get("/api/actions/focus").get_json()
    assert not data["today"] and not data["candidates"]
    assert not c.get(f"/api/actions/{ref}").get_json()["action"]["done"]


@pytest.mark.parametrize("operation", ["archive", "complete"])
def test_inactive_project_keeps_old_schedule_in_agenda_and_calendar(workspace, operation):
    c, h = workspace
    p = create_project(c, h)
    day = dashboard.datetime.now(web_common.CST).date().isoformat()
    a = task(p, due_date=day)
    ref = f"project:{p['id']}:{a['id']}"
    item = schedule_store.create_item("alice", "one_off", {"title": a["name"], "action_ref": ref, "date": day, "start_time": "19:00", "end_time": "19:30"})
    r = c.post(f"/api/projects/{p['id']}/{operation}", headers=h)
    assert r.status_code == 200
    agenda = c.get(f"/api/agenda?start={day}&end={day}").get_json()
    assert [event["title"] for event in agenda["days"][0]["timed"]] == [a["name"]]
    assert not agenda["days"][0]["planned"]
    assert not c.get("/api/actions/focus").get_json()["today"]
    assert any(i["uid"] == f"schedule-oneoff-{item['id']}@canvas-dashboard" for i in workspace_service._calendar_items("alice", category="schedule"))
    c.post(f"/api/projects/{p['id']}/reopen", headers=h)
    assert c.get(f"/api/agenda?start={day}&end={day}").get_json()["days"][0]["timed"][0]["id"] == item["id"]
    assert project_store.calendar_items("alice")[0]["uid"] == f"project-task-{p['id']}-{a['id']}@canvas-dashboard"


def test_permanent_delete_filters_agenda_and_cleans_project(workspace):
    c, h = workspace
    p = create_project(c, h)
    day = dashboard.datetime.now(web_common.CST).date().isoformat()
    a = task(p, due_date=day)
    ref = f"project:{p['id']}:{a['id']}"
    schedule_store.create_item("alice", "one_off", {"title": a["name"], "action_ref": ref, "date": day, "start_time": "19:00", "end_time": "19:30"})
    r = c.delete(f"/api/projects/{p['id']}", headers=h)
    assert r.status_code == 200
    agenda = c.get(f"/api/agenda?start={day}&end={day}").get_json()
    assert [event["title"] for event in agenda["days"][0]["timed"]] == [a["name"]]
    assert not agenda["days"][0]["planned"]
    assert project_store.load_projects("alice") == []


def test_task_reorder_and_delete(workspace):
    c, h = workspace
    p = create_project(c, h)
    a = task(p, details="保留完整方案", is_next_action=True)
    b = task(p, "另一个明确行动")
    p = project_store.load_projects("alice")[0]
    assert project_store.reorder_tasks("alice", p["id"], [{"id":b["id"], "group_id":None}, {"id":a["id"], "group_id":None}])
    assert c.get("/api/projects/trash").get_json()["tasks"] == []
    # Test permanent task delete
    assert c.delete(f"/api/projects/{p['id']}/tasks/{b['id']}", headers=h).status_code == 200
    assert len(project_store.load_projects("alice")[0]["tasks"]) == 1
    # Test permanent project delete
    assert c.delete(f"/api/projects/{p['id']}", headers=h).status_code == 200
    assert project_store.load_projects("alice") == []
    assert project_store.load_projects("bob", include_deleted=True) == []


def test_mcp_projects_preserve_context_and_management_versions():
    client = Mock()
    full = {"ok":True,"projects":[{"id":1,"updated_at":"v1","tasks":[{"id":2,"updated_at":"v2"}]}]}
    client.request.return_value = full
    assert json.loads(agent_mcp.handle_tool_call(client,"get_projects",{})) == full
    agent_mcp.handle_tool_call(client,"manage_project_record",{"project_id":1,"task_id":2,"operation":"delete","expected_updated_at":"v2"})
    client.request.assert_called_with("/api/agent/v1/projects/1/tasks/2/delete",method="POST",data={"expected_updated_at":"v2"})


def test_exported_rules_match_and_agent_auth_is_required(workspace):
    import io
    import zipfile
    import agent_auth
    c, h = workspace
    for endpoint in ("/api/agent/v1/actions/focus", "/api/agent/v1/projects/trash"):
        assert c.get(endpoint).status_code == 401
    token = agent_auth.create_token("alice", scopes=["read", "write", "delete"])
    auth = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/agent/v1/actions/focus", headers=auth).status_code == 200
    p = create_project(c,h)
    a = task(p)
    # Explicit multi-step requests remain possible: there is no server-side quota.
    assert c.post(f"/api/agent/v1/projects/{p['id']}/tasks",json={"name":"另一条明确行动","request_id":"explicit-second"},headers=auth).status_code == 201
    assert c.post(f"/api/agent/v1/projects/{p['id']}/tasks/{a['id']}/delete",json={"expected_updated_at":a["updated_at"]},headers=auth).status_code == 200
    assert c.get("/api/agent/v1/projects/trash",headers=auth).get_json()["tasks"] == []
    assert a["id"] not in [t["id"] for t in project_store.load_projects("alice")[0]["tasks"]]
    bundle = c.get("/api/agent/export/skill-bundle.zip")
    with zipfile.ZipFile(io.BytesIO(bundle.data)) as z:
        skill = z.read("SKILL.md").decode("utf-8")
    assert agent_mcp.WRITING_RULES in skill
    # The installed MCP's initialize response must use the same rules; source bundle is inspectable.
    bundle = c.get("/api/agent/export/mcp-bundle.zip")
    with zipfile.ZipFile(io.BytesIO(bundle.data)) as z:
        source = next(z.read(n).decode("utf-8") for n in z.namelist() if n.endswith("canvas_mcp.py"))
    assert "get_project_focus" in source and "manage_project_record" in source
