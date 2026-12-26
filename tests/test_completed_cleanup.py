"""Tests for completed task auto-cleanup and manual clear."""
from datetime import datetime, timedelta
from playwright.sync_api import expect

import agent_ledger
import app as dashboard_app
import project_store
import recurring_todo_store
from storage import locked_json_update, read_json_file
from test_visual_regression import register_dashboard_user
import user_paths
import web_common


def _api_client(tmp_path, monkeypatch, username="alice"):
    monkeypatch.setattr(user_paths, "DATA_DIR", tmp_path)
    monkeypatch.setitem(dashboard_app.app.config, "TESTING", True)
    client = dashboard_app.app.test_client()
    with client.session_transaction() as session:
        session["username"] = username
        session["_csrf_token"] = f"csrf-{username}"
    client.csrf_headers = {"X-CSRF-Token": f"csrf-{username}"}
    return client


def test_auto_cleanup_deletes_expired_plain_custom_and_hides_track_and_recurring(tmp_path, monkeypatch):
    client = _api_client(tmp_path, monkeypatch, "alice")
    now = datetime.now(web_common.CST)
    old_iso = (now - timedelta(days=10)).isoformat()
    recent_iso = (now - timedelta(days=2)).isoformat()
    old_date = (now - timedelta(days=10)).date().isoformat()
    recent_date = (now - timedelta(days=2)).date().isoformat()

    # Create a plain custom todo (old completed), a plain custom todo (recent completed), and a track step (old completed)
    track = project_store.create_track("alice", {"name": "科研主线"})
    step = project_store.create_task("alice", track["id"], {"name": "主线已完成步骤"})
    project_store.update_task("alice", track["id"], step["id"], {"done": True})

    r_old = client.post("/api/custom/todos", json={"text": "旧普通待办"}, headers=client.csrf_headers).get_json()["todo"]
    r_recent = client.post("/api/custom/todos", json={"text": "新普通待办"}, headers=client.csrf_headers).get_json()["todo"]
    client.put(f"/api/custom/todos/{r_old['id']}", json={"done": True}, headers=client.csrf_headers)
    client.put(f"/api/custom/todos/{r_recent['id']}", json={"done": True}, headers=client.csrf_headers)

    # Backdate completion timestamps in custom_todos.json
    todos_path = user_paths.user_dir("alice") / "custom_todos.json"

    def backdate(items):
        for item in items:
            if item["id"] == r_old["id"]:
                item["completed_at"] = old_iso
                item["updated_at"] = old_iso
            elif item["id"] == r_recent["id"]:
                item["completed_at"] = recent_iso
                item["updated_at"] = recent_iso
            elif item["id"] == step["id"]:
                item["completed_at"] = old_iso
                item["updated_at"] = old_iso
        return items

    locked_json_update(todos_path, [], backdate)

    # Create recurring series with one old completed occurrence and one recent completed occurrence
    series = recurring_todo_store.create_series(
        "alice",
        {"title": "周报", "first_due_date": old_date, "interval_weeks": 1},
    )
    recurring_todo_store.complete_occurrence("alice", series["id"], old_date, True)
    recurring_todo_store.complete_occurrence("alice", series["id"], recent_date, True)

    rec_path = user_paths.user_dir("alice") / "recurring_todos.json"

    def backdate_rec(store):
        for s in store.get("series", []):
            if s["id"] == series["id"]:
                s["occurrences"][old_date]["completed_at"] = old_iso
                s["occurrences"][old_date]["updated_at"] = old_iso
                s["occurrences"][recent_date]["completed_at"] = recent_iso
                s["occurrences"][recent_date]["updated_at"] = recent_iso
        return store

    locked_json_update(rec_path, {}, backdate_rec)

    # Default retention is 7 days:
    custom_resp = client.get("/api/custom/todos").get_json()
    custom_texts = [t["text"] for t in custom_resp["data"]]
    assert "旧普通待办" not in custom_texts
    assert "新普通待办" in custom_texts

    # Old plain custom todo was physically deleted and recorded in agent_ledger with actor="system"
    stored_ids = {t["id"] for t in read_json_file(todos_path, [])}
    assert r_old["id"] not in stored_ids
    assert r_recent["id"] in stored_ids
    assert step["id"] in stored_ids  # Track step NEVER physically deleted
    events = agent_ledger.changes("alice", "initial:0")["events"]
    assert any(
        e["entity_type"] == "custom_todo"
        and e["action"] == "deleted"
        and e["entity_id"] == f"custom:{r_old['id']}"
        and e["actor"] == "system"
        for e in events
    )

    # Old recurring completed occurrence hidden, NOT resurrected as pending
    rec_done = [t for t in custom_resp["data"] if t.get("is_recurring") and t.get("done")]
    assert [t["original_due_date"] for t in rec_done] == [recent_date]
    rec_pending = [t for t in custom_resp["data"] if t.get("is_recurring") and not t.get("done")]
    assert all(t["original_due_date"] != old_date for t in rec_pending)

    # Old track step hidden from /api/projects/todos, but Track overview still counts it as completed
    proj_todos = client.get("/api/projects/todos").get_json()["items"]
    assert all(item["todo_id"] != step["id"] for item in proj_todos)
    overview = client.get("/api/tracks/overview").get_json()
    assert overview["active_tracks"][0]["completed_count"] == 1
    assert overview["active_tracks"][0]["total_count"] == 1

    # Changing retention to 30 days restores track step & old recurring occurrence, while deleted plain custom stays gone
    client.put("/api/dashboard/preferences", json={"completed_retention_days": 30}, headers=client.csrf_headers)
    proj_todos_30 = client.get("/api/projects/todos").get_json()["items"]
    assert any(item["todo_id"] == step["id"] for item in proj_todos_30)
    custom_resp_30 = client.get("/api/custom/todos").get_json()
    assert "旧普通待办" not in [t["text"] for t in custom_resp_30["data"]]
    rec_done_30 = {t["original_due_date"] for t in custom_resp_30["data"] if t.get("is_recurring") and t.get("done")}
    assert {old_date, recent_date} <= rec_done_30


def test_manual_clear_completed_todos_and_reopen_recovery(tmp_path, monkeypatch):
    client = _api_client(tmp_path, monkeypatch, "alice")
    today_str = datetime.now(web_common.CST).date().isoformat()

    track = project_store.create_track("alice", {"name": "课程主线"})
    step = project_store.create_task("alice", track["id"], {"name": "主线完成项"})
    project_store.update_task("alice", track["id"], step["id"], {"done": True})

    plain_done = client.post("/api/custom/todos", json={"text": "已完成普通待办"}, headers=client.csrf_headers).get_json()["todo"]
    plain_pending = client.post("/api/custom/todos", json={"text": "未完成普通待办"}, headers=client.csrf_headers).get_json()["todo"]
    client.put(f"/api/custom/todos/{plain_done['id']}", json={"done": True}, headers=client.csrf_headers)

    series = recurring_todo_store.create_series("alice", {"title": "每周锻炼", "first_due_date": today_str, "interval_weeks": 1})
    recurring_todo_store.complete_occurrence("alice", series["id"], today_str, True)

    clear_resp = client.post("/api/todos/completed/clear", headers=client.csrf_headers)
    assert clear_resp.status_code == 200
    summary = clear_resp.get_json()
    assert summary["ok"] is True
    assert summary["deleted_custom_count"] == 1
    assert summary["archived_track_count"] == 1
    assert summary["archived_recurring_count"] == 1
    assert summary["total_cleared"] == 3

    # Homepage lists now have no completed items, while pending remains
    custom_data = client.get("/api/custom/todos").get_json()["data"]
    assert [t["text"] for t in custom_data if not t.get("is_recurring") and t.get("track_id") is None] == ["未完成普通待办"]
    assert not any(t.get("done") for t in custom_data if t.get("is_recurring"))
    assert client.get("/api/projects/todos").get_json()["items"] == []

    # Track overview still preserves completed step
    overview = client.get("/api/tracks/overview").get_json()
    assert overview["active_tracks"][0]["completed_count"] == 1

    # Reopening and re-completing the track step makes it visible again on homepage
    project_store.update_task("alice", track["id"], step["id"], {"done": False})
    project_store.update_task("alice", track["id"], step["id"], {"done": True})
    proj_todos = client.get("/api/projects/todos").get_json()["items"]
    assert any(item["todo_id"] == step["id"] and item["done"] for item in proj_todos)


def test_browser_clear_completed_and_settings_retention(live_app, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        username = register_dashboard_user(page, live_app, "cleanupui")
        now = dashboard_app.datetime.now(web_common.CST)
        old_iso = (now - timedelta(days=10)).isoformat()

        # Seed a track with one recent completed step and one old completed step
        track = project_store.create_track(username, {"name": "实验主线"})
        recent_step = project_store.create_task(username, track["id"], {"name": "近期完成步骤"})
        old_step = project_store.create_task(username, track["id"], {"name": "十天前完成步骤"})
        project_store.update_task(username, track["id"], recent_step["id"], {"done": True})
        project_store.update_task(username, track["id"], old_step["id"], {"done": True})

        todos_path = user_paths.user_dir(username) / "custom_todos.json"

        def backdate_old_step(items):
            for item in items:
                if item["id"] == old_step["id"]:
                    item["completed_at"] = old_iso
                    item["updated_at"] = old_iso
            return items

        locked_json_update(todos_path, [], backdate_old_step)

        page.reload()
        completed_group = page.locator('#todo-list .todo-group[data-group-key="completed"]')
        expect(completed_group).to_be_visible()
        # Expand completed group and verify default 7-day retention hides 10-day-old step
        completed_group.locator(".todo-group-heading-left").click()
        expect(completed_group.get_by_text("近期完成步骤")).to_be_visible()
        expect(completed_group.get_by_text("十天前完成步骤")).to_have_count(0)

        # Go to Settings -> set retention to 30 days -> verify old step returns
        page.locator('[data-dashboard-view="settings"]').click()
        btn_30 = page.locator('[data-completed-retention="30"]')
        expect(btn_30).to_be_visible()
        with page.expect_response(lambda r: "/api/dashboard/preferences" in r.url and r.request.method == "PUT" and r.ok):
            btn_30.click()
        expect(btn_30).to_have_attribute("aria-pressed", "true")

        page.locator('[data-dashboard-view="overview"]').click()
        expect(completed_group.get_by_text("十天前完成步骤")).to_be_visible()

        # Click "清空已完成" without collapsing the group; confirm in modal
        clear_btn = completed_group.locator(".todo-group-clear-btn")
        expect(clear_btn).to_be_visible()
        clear_btn.click()
        confirm_dialog = page.locator("dialog.ui-confirm-dialog[open], dialog[open]").filter(has_text="清空已完成任务")
        expect(confirm_dialog).to_be_visible()
        with page.expect_response(lambda r: "/api/todos/completed/clear" in r.url and r.request.method == "POST" and r.ok):
            confirm_dialog.get_by_role("button", name="确认清空").click()

        expect(page.locator('#todo-list .todo-group[data-group-key="completed"]')).to_have_count(0)
        # Right-rail Track card still shows 2/2 progress
        expect(page.locator("#project-overview-content")).to_contain_text("2/2")
    finally:
        page.close()
