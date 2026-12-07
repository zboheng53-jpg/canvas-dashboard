"""Tests for custom tag storage, API endpoints, projections, and cleanup."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import agent_auth
import agent_ledger
import app as dashboard_app
import recurring_todo_store
from services import workspace as workspace_service
import tag_store
import user_paths

CST = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def client_env(tmp_path, monkeypatch, isolated_data):
    agent_auth.auth.register("alice", "password1")
    agent_auth.auth.register("bob", "password1")
    monkeypatch.setattr(user_paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app, "user_dir", user_paths.user_dir)
    monkeypatch.setattr(workspace_service, "user_dir", user_paths.user_dir)
    monkeypatch.setattr(agent_auth, "DATA_DIR", tmp_path)
    monkeypatch.setattr(agent_auth, "user_dir", user_paths.user_dir)
    dashboard_app.app.config.update(TESTING=True)

    alice = dashboard_app.app.test_client()
    with alice.session_transaction() as sess:
        sess.update(username="alice", _csrf_token="csrf")
    bob = dashboard_app.app.test_client()
    with bob.session_transaction() as sess:
        sess.update(username="bob", _csrf_token="csrf")
    return alice, bob, {"X-CSRF-Token": "csrf"}


def test_tag_store_crud_uniqueness_and_validation(client_env):
    _alice, _bob, _h = client_env

    t1 = tag_store.create_tag("alice", "  高数作业  ", "blue")
    assert t1["name"] == "高数作业"
    assert t1["color"] == "blue"

    # Case-insensitive & NFKC uniqueness
    with pytest.raises(ValueError):
        tag_store.create_tag("alice", "高数作业", "indigo")
    t_math = tag_store.find_tag_by_name("alice", "Math")
    assert t_math is None

    created_math = tag_store.create_tag("alice", "Math", "emerald")
    assert tag_store.find_tag_by_name("alice", "ｍａｔｈ")["id"] == created_math["id"]
    with pytest.raises(ValueError):
        tag_store.create_tag("alice", "MATH", "rose")

    # get_or_create_tag returns existing instead of raising
    reused = tag_store.get_or_create_tag("alice", "math", "amber")
    assert reused["id"] == created_math["id"]
    assert reused["color"] == "emerald"

    # Invalid names / colors
    for bad_name in ("", "   ", "a" * 25, "line1\nline2"):
        with pytest.raises(ValueError):
            tag_store.create_tag("alice", bad_name)
    with pytest.raises(ValueError):
        tag_store.create_tag("alice", "有效", "magenta")

    # Rename & color update
    renamed = tag_store.rename_tag("alice", t1["id"], name="微积分", color="violet")
    assert renamed["name"] == "微积分"
    assert renamed["color"] == "violet"

    # Cannot rename to collide with another tag
    with pytest.raises(ValueError):
        tag_store.rename_tag("alice", t1["id"], name="math")


def test_tag_api_projections_user_isolation_and_delete_cleanup(client_env, monkeypatch):
    alice, bob, headers = client_env
    events = []
    monkeypatch.setattr(
        agent_ledger,
        "record_entity_event",
        lambda u, et, act, eid, payload=None, *, actor="web": events.append((u, et, act, eid, actor)),
        raising=False,
    )

    # Create tag via API
    res = alice.post("/api/tags", json={"name": "课程作业", "color": "teal"}, headers=headers)
    assert res.status_code == 201
    tag = res.get_json()["tag"]
    assert tag["name"] == "课程作业"
    assert tag["color"] == "teal"

    # User isolation
    assert bob.get("/api/tags").get_json()["tags"] == []
    assert bob.put(f"/api/tags/{tag['id']}", json={"name": "偷改"}, headers=headers).status_code == 404
    assert bob.delete(f"/api/tags/{tag['id']}", headers=headers).status_code == 404

    # Create custom todo with tag_id + labels untouched
    todo_res = alice.post(
        "/api/custom/todos",
        json={"text": "完成实验报告", "tag_id": tag["id"], "labels": ["lab"]},
        headers=headers,
    )
    assert todo_res.status_code == 200
    todo = todo_res.get_json()["todo"]
    assert todo["tag_id"] == tag["id"]
    assert todo["tag_name"] == "课程作业"
    assert todo["tag_color"] == "teal"
    assert todo["labels"] == ["lab"]

    # Create recurring todo with tag_id
    due = (datetime.now(CST).date() + timedelta(days=1)).isoformat()
    rec_res = alice.post(
        "/api/recurring-todos",
        json={"title": "每周打卡", "first_due_date": due, "interval_weeks": 1, "tag_id": tag["id"]},
        headers=headers,
    )
    assert rec_res.status_code == 201
    series = rec_res.get_json()["series"]
    assert series["tag_id"] == tag["id"]
    assert series["tag_name"] == "课程作业"

    # GET /api/custom/todos projects tag_name and tag_color for both custom & recurring
    listing = alice.get("/api/custom/todos").get_json()["data"]
    assert len(listing) == 2
    assert all(item["tag_name"] == "课程作业" and item["tag_color"] == "teal" for item in listing)

    # Rename tag immediately reflects in todo projections
    assert alice.put(f"/api/tags/{tag['id']}", json={"name": "专业课", "color": "rose"}, headers=headers).status_code == 200
    listing = alice.get("/api/custom/todos").get_json()["data"]
    assert all(item["tag_name"] == "专业课" and item["tag_color"] == "rose" for item in listing)

    # Delete tag clears tag_id on custom_todos and recurring_todos
    assert alice.delete(f"/api/tags/{tag['id']}", headers=headers).status_code == 200
    listing = alice.get("/api/custom/todos").get_json()["data"]
    assert all(item["tag_id"] is None and item["tag_name"] is None and item["tag_color"] is None for item in listing)
    assert recurring_todo_store.get_series("alice", series["id"])["tag_id"] is None

    # Invalid tag_id on todo creation rejected
    bad_todo = alice.post("/api/custom/todos", json={"text": "坏标签", "tag_id": 999}, headers=headers)
    assert bad_todo.status_code == 400

    # Ledger events recorded with actor="web"
    assert any(e[:3] == ("alice", "tag", "created") and e[4] == "web" for e in events)
    assert any(e[:3] == ("alice", "tag", "updated") and e[4] == "web" for e in events)
    assert any(e[:3] == ("alice", "tag", "deleted") and e[4] == "web" for e in events)
    assert any(e[:3] == ("alice", "custom_todo", "created") and e[4] == "web" for e in events)
    assert any(e[:3] == ("alice", "recurring_todo", "created") and e[4] == "web" for e in events)


def test_auto_distinct_color_selection_when_color_omitted(client_env):
    _alice, _bob, _h = client_env
    t1 = tag_store.create_tag("alice", "科研")
    t2 = tag_store.create_tag("alice", "英语")
    t3 = tag_store.create_tag("alice", "实验")
    assert len({t1["color"], t2["color"], t3["color"]}) == 3
    reused = tag_store.get_or_create_tag("alice", "英语")
    assert reused["color"] == t2["color"]
    t4 = tag_store.get_or_create_tag("alice", "社团")
    assert t4["color"] not in {t1["color"], t2["color"], t3["color"]}
    # Extended curated palette colors (orange / pink) are accepted
    t5 = tag_store.create_tag("alice", "健身", "orange")
    t6 = tag_store.create_tag("alice", "阅读", "pink")
    assert t5["color"] == "orange"
    assert t6["color"] == "pink"
