import agent_ledger
import user_paths
from action_contract import fingerprint
from storage import read_json_file, write_json_file
from test_action_workspace import workspace
from test_agent_v2 import issue, tool


def test_legacy_project_routes_and_agent_use_the_same_track_and_review(workspace):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    project_file = folder / "projects.json"
    sidecar = folder / "track_reviews_fallback.json"
    legacy = {"version": 3, "projects": [{"id": 7, "name": "旧项目", "tasks": [
        {"id": 1, "name": "旧步骤"},
    ]}]}
    write_json_file(project_file, legacy)
    legacy_review = "2026-07-01T12:00:00+08:00"
    write_json_file(sidecar, {"7": legacy_review})
    original = project_file.read_bytes()
    reviews = sidecar.read_bytes()

    projects = client.get("/api/projects").get_json()
    tracks = client.get("/api/tracks").get_json()
    assert projects["projects"] == tracks["tracks"]
    step = tracks["tracks"][0]["tasks"][0]
    assert step["legacy_ref"] == "project:7:1"
    assert tracks["tracks"][0]["last_reviewed_at"] == legacy_review
    assert (folder / "projects.json.v3.bak").read_bytes() == original
    assert client.get("/api/tracks/overview").get_json() == client.get("/api/projects/overview").get_json()

    token = issue(client, headers, mode="full_collaborate")["token"]
    reviewed = tool(client, token, "manage_track", {"action": "review", "id": 7}).get_json()["track"]
    assert reviewed["last_reviewed_at"] != legacy_review
    assert read_json_file(project_file, {})["projects"][0]["last_reviewed_at"] == reviewed["last_reviewed_at"]
    assert sidecar.read_bytes() == reviews

    paused = client.post("/api/projects/7/archive", headers=headers).get_json()
    assert set(paused) == {"ok", "project"} and paused["project"]["status"] == "paused"
    reopened = client.post("/api/tracks/7/reopen", headers=headers).get_json()
    assert reopened["project"] == reopened["track"] and reopened["track"]["status"] == "active"
    assert client.post("/api/projects/7/groups", headers=headers).status_code == 410
    assert client.post("/api/projects/99/reopen", headers=headers).get_json()["code"] == "project_not_found"
    assert client.post("/api/tracks/99/reopen", headers=headers).get_json()["code"] == "track_not_found"


def test_agent_uses_legacy_completion_dates_when_track_has_no_progress_timestamp(workspace):
    client, headers = workspace
    track_id = client.post("/api/tracks", headers=headers, json={"name": "听力"}).get_json()["track"]["id"]
    first = "2026-07-01T12:00:00+08:00"
    later = "2026-07-02T12:00:00+08:00"
    write_json_file(user_paths.user_dir("alice") / "custom_todos.json", [
        {"id": 1, "text": "新格式", "track_id": track_id, "done": True, "completed_at": first},
        {"id": 2, "text": "旧格式", "track_id": track_id, "done": True, "created_at": later},
    ])
    token = issue(client, headers, mode="full_collaborate")["token"]
    summary, = tool(client, token, "get_overview").get_json()["tracks_summary"]
    assert summary["last_progress_at"] == later and summary["completed_count"] == 2

    path = user_paths.user_dir("alice") / "projects.json"
    state = read_json_file(path, {})
    state["projects"][0]["last_progress_at"] = first
    write_json_file(path, state)
    summary, = tool(client, token, "get_overview").get_json()["tracks_summary"]
    assert summary["last_progress_at"] == first


def test_personal_writes_share_identity_versions_and_ledger_across_entry_points(workspace):
    client, headers = workspace
    token = issue(client, headers, mode="full_collaborate")["token"]
    actor = f"agent:{tool(client, token, 'get_overview').get_json()['token_id']}"
    cursor = agent_ledger.changes("alice")["cursor"]
    created = tool(client, token, "create_task", {"title": "听力练习", "request_id": "listen"}).get_json()
    replayed = client.post("/api/custom/todos", headers={**headers, "Idempotency-Key": "listen"}, json={"text": "听力练习"})
    assert replayed.status_code == 200
    todo = replayed.get_json()["todo"]
    assert todo["ref"] == created["id"]

    old_url = f"/api/custom/todos/{todo['id']}"
    modern_url = f"/api/actions/{todo['ref']}"
    stale = client.put(old_url, headers=headers, json={"subtasks": [{"text": "被拒绝"}], "updated_at": "stale"})
    assert stale.status_code == 409 and stale.get_json()["code"] == "custom_todo_conflict"
    done = client.put(modern_url, headers=headers, json={"done": True, "expected_updated_at": todo["updated_at"]})
    assert done.status_code == 200 and done.get_json()["action"]["done"] is True
    reopened = tool(client, token, "update_task", {"id": todo["ref"], "status": "pending"})
    assert reopened.status_code == 200 and reopened.get_json()["status"] == "pending"
    assert client.get(modern_url).get_json()["action"]["done"] is False
    assert client.put("/api/custom/todos/999", headers=headers, json={"done": True}).get_json() == {"ok": True, "todo": None}

    records = read_json_file(user_paths.user_dir("alice") / "custom_todos.json", [])
    assert len(records) == 1 and records[0]["completed_at"] is None
    events = agent_ledger.changes("alice", cursor)["events"]
    assert [(e["action"], e["actor"]) for e in events if e["entity_type"] == "custom_todo"] == [
        ("created", actor), ("completed", "web"), ("updated", actor),
    ]


def test_agent_replays_old_fingerprint_only_for_the_original_track(workspace):
    client, headers = workspace
    first = client.post("/api/tracks", headers=headers, json={"name": "英语"}).get_json()["track"]["id"]
    other = client.post("/api/tracks", headers=headers, json={"name": "运动"}).get_json()["track"]["id"]
    token = issue(client, headers, mode="full_collaborate")["token"]
    args = {"title": "历史待办", "request_id": "legacy", "track_id": first}
    created = tool(client, token, "create_task", args).get_json()
    path = user_paths.user_dir("alice") / "custom_todos.json"
    records = read_json_file(path, [])
    records[0]["request_fingerprint"] = fingerprint({"text": "历史待办", "labels": []})
    write_json_file(path, records)
    before = path.read_bytes()

    assert tool(client, token, "create_task", args).get_json()["id"] == created["id"]
    assert tool(client, token, "create_task", {**args, "track_id": other}).status_code == 409
    assert path.read_bytes() == before
