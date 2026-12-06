"""Tests for task tracking state, Long-Term Tracks v4 migration, and Track APIs."""
from datetime import datetime, timedelta
import json
from zoneinfo import ZoneInfo

import pytest

import agent_auth
import agent_ledger
import app as dashboard_app
import canvas_auth
import project_store
from services import workspace as workspace_service
import tag_store
import user_paths

CST = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def env(tmp_path, monkeypatch, isolated_data):
    agent_auth.auth.register("alice", "password1")
    monkeypatch.setattr(user_paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app, "user_dir", user_paths.user_dir)
    monkeypatch.setattr(workspace_service, "user_dir", user_paths.user_dir)
    monkeypatch.setattr(agent_auth, "DATA_DIR", tmp_path)
    monkeypatch.setattr(agent_auth, "user_dir", user_paths.user_dir)
    dashboard_app.app.config.update(TESTING=True)
    client = dashboard_app.app.test_client()
    with client.session_transaction() as sess:
        sess.update(username="alice", _csrf_token="csrf")
    return client, {"X-CSRF-Token": "csrf"}


def test_custom_todo_tracking_state_and_review(env):
    client, headers = env
    today = datetime.now(CST).date()
    future_day = (today + timedelta(days=5)).isoformat()
    past_day = (today - timedelta(days=1)).isoformat()

    todo = client.post("/api/custom/todos", json={"text": "写论文初稿"}, headers=headers).get_json()["todo"]
    assert todo["tracking_state"] == "active"
    assert todo["snooze_until"] is None
    assert todo["last_reviewed_at"] is None
    assert todo["is_deferred"] is False

    # Snoozed without snooze_until fails
    bad = client.put(f"/api/custom/todos/{todo['id']}", json={"tracking_state": "snoozed"}, headers=headers)
    assert bad.status_code == 400

    # Snoozed to future -> is_deferred True
    snoozed = client.put(
        f"/api/custom/todos/{todo['id']}",
        json={"tracking_state": "snoozed", "snooze_until": future_day, "review": True},
        headers=headers,
    ).get_json()["todo"]
    assert snoozed["tracking_state"] == "snoozed"
    assert snoozed["snooze_until"] == future_day
    assert snoozed["last_reviewed_at"] is not None
    assert snoozed["is_deferred"] is True

    # Snoozed until yesterday -> surfaced (is_deferred False)
    surfaced = client.put(
        f"/api/custom/todos/{todo['id']}",
        json={"tracking_state": "snoozed", "snooze_until": past_day},
        headers=headers,
    ).get_json()["todo"]
    assert surfaced["is_deferred"] is False

    # Someday via /api/actions/<ref> -> is_deferred True, clears snooze_until
    someday = client.put(
        f"/api/actions/{todo['ref']}",
        json={"tracking_state": "someday"},
        headers=headers,
    ).get_json()["action"]
    assert someday["tracking_state"] == "someday"
    assert someday["snooze_until"] is None
    assert someday["is_deferred"] is True

    # Return to active
    active = client.put(
        f"/api/actions/{todo['ref']}",
        json={"tracking_state": "active"},
        headers=headers,
    ).get_json()["action"]
    assert active["tracking_state"] == "active"
    assert active["is_deferred"] is False


def test_recurring_and_platform_tracking_via_actions(env, monkeypatch):
    client, headers = env
    today = datetime.now(CST).date()
    due = (today + timedelta(days=1)).isoformat()
    future = (today + timedelta(days=4)).isoformat()

    series = client.post(
        "/api/recurring-todos",
        json={"title": "每周复盘", "first_due_date": due, "interval_weeks": 1},
        headers=headers,
    ).get_json()["series"]
    ref = f"recurring:{series['id']}:{due}"
    tag = tag_store.create_tag("alice", "复盘", "indigo")

    updated = client.put(
        f"/api/actions/{ref}",
        json={"tracking_state": "snoozed", "snooze_until": future, "review": True, "tag_id": tag["id"]},
        headers=headers,
    ).get_json()["action"]
    assert updated["tracking_state"] == "snoozed"
    assert updated["snooze_until"] == future
    assert updated["last_reviewed_at"] is not None
    assert updated["is_deferred"] is True
    assert updated["tag_id"] == tag["id"]
    assert updated["tag_name"] == "复盘"

    # Platform item tracking fallback via getattr(store, "set_tracking", None)
    cache = user_paths.user_dir("alice") / "canvas_cache.json"
    cache.write_text(json.dumps([{"id": "c1", "title": "数字逻辑作业", "due_ts": f"{due}T23:59:00Z"}]), encoding="utf-8")

    # 1. Without set_tracking on store: no crash, validation still runs
    assert client.put("/api/actions/canvas:c1", json={"tracking_state": "snoozed"}, headers=headers).status_code == 400
    assert client.put("/api/actions/canvas:c1", json={"tracking_state": "someday"}, headers=headers).status_code == 200

    # 2. With set_tracking on store: called with expected args
    calls = []

    def fake_set_tracking(username, item_id, *, tracking_state=None, snooze_until=None, review=False, actor="web"):
        calls.append((username, item_id, tracking_state, snooze_until, review, actor))

    monkeypatch.setattr(canvas_auth._state_store, "set_tracking", fake_set_tracking, raising=False)
    res = client.put(
        "/api/actions/canvas:c1",
        json={"tracking_state": "snoozed", "snooze_until": future, "review": True},
        headers=headers,
    )
    assert res.status_code == 200
    assert calls == [("alice", "canvas:legacy:c1", "snoozed", future, True, "web")]


def test_v3_projects_idempotent_migration_to_v4_tracks_and_custom_todos(env):
    client, headers = env
    p_file = user_paths.user_dir("alice") / "projects.json"
    v3_payload = {
        "version": 3,
        "next_project_id": 3,
        "last_viewed_project_id": 2,
        "projects": [
            {
                "id": 2,
                "name": "毕业设计",
                "objective": "完成系统原型",
                "due_date": "2026-12-30",
                "status": "active",
                "sort_order": 0,
                "groups": [{"id": 10, "name": "实验", "sort_order": 0}],
                "tasks": [
                    {
                        "id": 5,
                        "name": "搭建环境",
                        "details": "安装依赖",
                        "group_id": 10,
                        "due_date": "2026-12-10",
                        "done": False,
                        "highlighted": True,
                        "sort_order": 0,
                        "subtasks": [{"id": 1, "text": "装 Python", "done": True}],
                        "created_at": "2026-11-01T10:00:00+08:00",
                        "updated_at": "2026-11-01T10:00:00+08:00",
                    },
                    {
                        "id": 6,
                        "name": "已删除步骤",
                        "deleted_at": "2026-11-02T10:00:00+08:00",
                    },
                ],
            },
            {
                "id": 1,
                "name": "旧归档项目",
                "status": "archived",
                "archived_at": "2026-10-01T10:00:00+08:00",
                "tasks": [],
            },
        ],
    }
    p_file.write_text(json.dumps(v3_payload, ensure_ascii=False), encoding="utf-8")

    # Trigger migration via /api/tracks
    res = client.get("/api/tracks")
    assert res.status_code == 200
    tracks = res.get_json()["tracks"]
    assert [t["id"] for t in tracks] == [2, 1]
    assert tracks[0]["tasks"][0]["details"] == "[实验] 安装依赖"
    assert tracks[0]["tasks"][0]["uid"] == "project-task-2-5@canvas-dashboard"
    assert tracks[0]["tasks"][0]["legacy_ref"] == "project:2:5"
    assert len(tracks[0]["tasks"]) == 1  # deleted task skipped
    assert tracks[1]["status"] == "paused"
    assert tracks[1]["paused_at"] == "2026-10-01T10:00:00+08:00"

    # Backup created
    bak_file = user_paths.user_dir("alice") / "projects.json.v3.bak"
    assert bak_file.exists()
    assert json.loads(bak_file.read_text(encoding="utf-8"))["version"] == 3

    # projects.json upgraded to v4 without tasks/groups
    migrated_raw = json.loads(p_file.read_text(encoding="utf-8"))
    assert migrated_raw["version"] == 4
    assert all("tasks" not in p and "groups" not in p for p in migrated_raw["projects"])

    # Repeated calls are idempotent (no duplicate steps)
    client.get("/api/custom/todos")
    todos = client.get("/api/custom/todos").get_json()["data"]
    assert len(todos) == 1
    assert todos[0]["track_id"] == 2
    assert todos[0]["track_name"] == "毕业设计"

    # Legacy action ref still resolves
    action = client.get("/api/actions/project:2:5").get_json()["action"]
    assert action["title"] == "搭建环境"
    assert action["track_id"] == 2

    # Apple Calendar UIDs preserved
    cal_uids = {item["uid"] for item in project_store.calendar_items("alice")}
    assert cal_uids == {
        "project-due-2@canvas-dashboard",
        "project-task-2-5@canvas-dashboard",
    }


def test_tracks_endpoints_ordering_and_custom_todo_assignment(env, monkeypatch):
    client, headers = env
    events = []
    monkeypatch.setattr(
        agent_ledger,
        "record_entity_event",
        lambda u, et, act, eid, payload=None, *, actor="web": events.append((u, et, act, eid, actor)),
        raising=False,
    )

    t1 = client.post("/api/tracks", json={"name": "考研数学", "objective": "刷完真题"}, headers=headers).get_json()["track"]
    t2 = client.post("/api/tracks", json={"name": "科研实验"}, headers=headers).get_json()["track"]

    # Add steps via /api/custom/todos with track_id
    s_later = client.post("/api/custom/todos", json={"text": "较晚截止", "due_date": "2026-12-20", "track_id": t1["id"]}, headers=headers).get_json()["todo"]
    s_undated = client.post("/api/custom/todos", json={"text": "无日期步骤", "track_id": t1["id"]}, headers=headers).get_json()["todo"]
    s_soon = client.post("/api/custom/todos", json={"text": "较早截止", "due_date": "2026-12-08", "track_id": t1["id"]}, headers=headers).get_json()["todo"]
    s_star = client.post("/api/custom/todos", json={"text": "星标步骤", "highlighted": True, "track_id": t1["id"]}, headers=headers).get_json()["todo"]

    assert s_undated["track_id"] == t1["id"]
    assert s_undated["track_name"] == "考研数学"

    # Overview orders active steps: highlighted desc, due_date asc nulls last, track_order asc, id asc
    overview = client.get("/api/tracks/overview").get_json()
    assert overview["active_track_count"] == 2
    track1_ov = overview["tracks"][0]
    assert [t["id"] for t in track1_ov["tasks"]] == [s_star["id"], s_soon["id"], s_later["id"], s_undated["id"]]
    assert (track1_ov["completed_count"], track1_ov["pending_count"], track1_ov["total_count"]) == (0, 4, 4)

    # Complete a step via /api/custom/todos/<id> updates last_progress_at
    assert client.put(f"/api/custom/todos/{s_star['id']}", json={"done": True}, headers=headers).status_code == 200
    detail = client.get(f"/api/tracks/{t1['id']}").get_json()["track"]
    assert (detail["completed_count"], detail["pending_count"], detail["total_count"]) == (1, 3, 4)
    assert detail["last_progress_at"] is not None

    # Review, pause, reopen, complete, reorder
    reviewed = client.post(f"/api/tracks/{t1['id']}/review", headers=headers).get_json()["track"]
    assert reviewed["last_reviewed_at"] is not None

    reordered = client.post("/api/tracks/reorder", json={"track_ids": [t2["id"], t1["id"]]}, headers=headers)
    assert reordered.status_code == 200
    assert [t["id"] for t in reordered.get_json()["tracks"]] == [t2["id"], t1["id"]]

    paused = client.post(f"/api/tracks/{t1['id']}/pause", headers=headers).get_json()["track"]
    assert paused["status"] == "paused"
    assert paused["paused_at"] is not None

    reopened = client.post(f"/api/tracks/{t1['id']}/reopen", headers=headers).get_json()["track"]
    assert reopened["status"] == "active"

    completed = client.post(f"/api/tracks/{t1['id']}/complete", headers=headers).get_json()["track"]
    assert completed["status"] == "completed"

    # Attach standalone custom todo to active track t2, then detach it
    standalone = client.post("/api/custom/todos", json={"text": "独立待办", "due_date": "2026-12-15"}, headers=headers).get_json()["todo"]
    assert standalone["track_id"] is None
    attached = client.put(
        f"/api/actions/{standalone['ref']}",
        json={"track_id": t2["id"]},
        headers=headers,
    ).get_json()["action"]
    assert attached["track_id"] == t2["id"]
    assert attached["track_name"] == "科研实验"
    assert any(item["uid"] == f"project-task-{t2['id']}-{standalone['id']}@canvas-dashboard" for item in project_store.calendar_items("alice"))

    detached = client.put(
        f"/api/custom/todos/{standalone['id']}",
        json={"track_id": None},
        headers=headers,
    ).get_json()["todo"]
    assert detached["track_id"] is None
    assert detached["track_name"] is None

    assert any(e[:3] == ("alice", "track", "reviewed") for e in events)
    assert any(e[:3] == ("alice", "track", "paused") for e in events)
    assert any(e[:3] == ("alice", "track", "completed") for e in events)
