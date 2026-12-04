from services import workspace as workspace_service
import io
import json
import os
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

import agent_auth
import app as dashboard
import auth
import canvas_auth
import platform_sync
import project_store
import schedule_store
import storage
import user_paths

CST = timezone(timedelta(hours=8))


@pytest.fixture
def test_env(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(parents=True, exist_ok=True)
    for module in [dashboard, agent_auth, auth, canvas_auth, platform_sync, project_store, schedule_store, storage, user_paths]:
        for k, v in list(vars(module).items()):
            if isinstance(v, Path) and ("data" in str(v).lower() or k.endswith("_DIR") or k.endswith("_FILE") or k == "DATA_DIR"):
                monkeypatch.setattr(module, k, base / v.name if v.name != "data" and k != "DATA_DIR" else base)
    monkeypatch.setattr(user_paths, "DATA_DIR", base)
    dashboard.app.config.update(TESTING=True)
    auth.register("alice", "ReviewPass123!")
    auth.register("bob", "ReviewPass123!")
    alice_token = agent_auth.create_token("alice", scopes=["read", "write"], protocol=2)
    bob_token = agent_auth.create_token("bob", scopes=["read", "write"], protocol=2)
    client = dashboard.app.test_client()
    return {
        "base": base,
        "client": client,
        "alice_token": alice_token,
        "bob_token": bob_token,
        "alice_headers": {"Authorization": f"Bearer {alice_token}"},
        "bob_headers": {"Authorization": f"Bearer {bob_token}"},
    }


def test_atomic_write_preserves_file_on_write_interruption(tmp_path):
    target = tmp_path / "data.json"
    storage.write_json_file(target, {"original": "intact"})
    original_content = target.read_text(encoding="utf-8")

    real_fdopen = os.fdopen
    def fail_mid_write(*args, **kwargs):
        f = real_fdopen(*args, **kwargs)
        f.write(b'{"corrupt":')
        raise OSError("Simulated write interruption")

    with patch("os.fdopen", fail_mid_write):
        with pytest.raises(OSError):
            storage.write_json_file(target, {"new": "broken"})

    # Original file must be preserved
    assert target.read_text(encoding="utf-8") == original_content


def test_custom_todo_monotonic_id_never_reused(test_env):
    client = test_env["client"]
    with client.session_transaction() as sess:
        sess.update(username="alice", account_id=auth.account_metadata("alice")["account_id"], session_version=1, _csrf_token="csrf")
    csrf = {"X-CSRF-Token": "csrf"}

    # Create task 1
    r1 = client.post("/api/custom/todos", headers=csrf, json={"text": "Task 1"}).get_json()
    t1_id = r1["todo"]["id"]

    # Delete task 1
    client.delete(f"/api/custom/todos/{t1_id}", headers=csrf)

    # Create task 2
    r2 = client.post("/api/custom/todos", headers=csrf, json={"text": "Task 2"}).get_json()
    t2_id = r2["todo"]["id"]

    # ID must not be reused
    assert t2_id > t1_id


def test_proxy_fix_and_external_url_generation(test_env):
    client = test_env["client"]
    with client.session_transaction(base_url="http://canvas-dashboard.xyz") as session:
        session.update(username="alice", account_id=auth.account_metadata("alice")["account_id"], session_version=1)

    proxy_headers = {"Host": "canvas-dashboard.xyz", "X-Forwarded-Proto": "https"}
    res = client.get("/api/agent/settings-v2", base_url="http://canvas-dashboard.xyz", headers=proxy_headers)
    assert res.status_code == 200
    data = res.get_json()
    assert data["url"] == "https://canvas-dashboard.xyz/mcp"
    assert data["guide_url"] == "https://canvas-dashboard.xyz/api/agent/v2/guide"


def test_agent_auth_deleted_account_cannot_authenticate(test_env):
    client = test_env["client"]
    headers = test_env["alice_headers"]

    # Ping passes initially on MCP v2
    assert client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200

    # Delete alice from users.json (simulating orphaned files on abnormal deletion)
    storage.locked_json_update(auth.USERS_FILE, {}, lambda users: {k: v for k, v in users.items() if k != "alice"})

    # Ping must be rejected with 401
    res = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert res.status_code == 401


def test_agent_auth_single_user_corruption_does_not_break_others(test_env):
    client = test_env["client"]
    bob_headers = test_env["bob_headers"]
    base = test_env["base"]

    # Corrupt Alice's token file
    alice_token_file = base / "users" / "alice" / "agent_token.json"
    alice_token_file.write_text('{"bad": json', encoding="utf-8")

    # Bob's request must still succeed with 200
    res = client.post("/mcp", headers=bob_headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert res.status_code == 200


def test_agent_todos_contains_subtasks_and_sync_status(test_env):
    client = test_env["client"]
    headers = test_env["alice_headers"]
    with client.session_transaction() as sess:
        sess.update(username="alice", account_id=auth.account_metadata("alice")["account_id"], session_version=1, _csrf_token="csrf")
    csrf = {"X-CSRF-Token": "csrf"}

    # Create parent task & subtask via web API and enable personal mirror
    t = client.post("/api/custom/todos", headers=csrf, json={"text": "Parent Task"}).get_json()["todo"]
    storage.locked_json_update(user_paths.user_dir("alice") / "custom_todos.json", [], lambda ts: [
        dict(item, subtasks=[{"id": 101, "text": "Subtask 101", "done": False}]) if item["id"] == t["id"] else item for item in ts
    ])
    assert client.put("/api/agent/settings-v2", headers=csrf, json={"include_personal": True}).status_code == 200

    res = client.post("/api/agent/v2/tools/get_overview", headers=headers, json={}).get_json()
    assert "platforms" in res
    undated = res["tasks_summary"]["undated"]
    parent_row = next(item for item in undated if item["title"] == "Parent Task")
    assert parent_row["subtask_count"] == 1
    detail = client.post("/api/agent/v2/tools/get_task", headers=headers, json={"id": parent_row["id"]}).get_json()
    assert any(st["text"] == "Subtask 101" for st in detail["subtasks"])


def test_canvas_auth_retains_overdue_within_30_days():
    # Sample iCal with an assignment due 5 days ago
    past_date = (datetime.now(CST) - timedelta(days=5)).strftime("%Y%m%dT%H%M%S")
    ical_content = f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Test Calendar//EN
BEGIN:VEVENT
UID:event-12345
DTSTART:{past_date}
DTEND:{past_date}
SUMMARY:Overdue HW within 30 days
DESCRIPTION:课程: 操作系统
URL:https://canvas.tongji.edu.cn/assignments/12345
END:VEVENT
END:VCALENDAR
"""
    items = canvas_auth._parse_ical(ical_content)
    assert len(items) == 1
    assert items[0]["title"] == "Overdue HW within 30 days"


def test_register_per_ip_rate_limit(test_env):
    client = test_env["client"]
    dashboard._rate_limit_buckets.clear()

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "csrf-test-token"

    statuses = []
    for i in range(7):
        res = client.post(
            "/api/auth/register",
            headers={"X-CSRF-Token": "csrf-test-token", "X-Real-IP": "198.51.100.22"},
            json={"username": f"user_batch_{i}", "password": "ReviewPass123!"},
        )
        statuses.append(res.status_code)

    # First 5 attempts succeed, 6th and 7th get 429
    assert statuses[:5] == [200, 200, 200, 200, 200]
    assert statuses[5:] == [429, 429]
