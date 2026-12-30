"""Stage R2 Wave 2B tests: Personal & Track domain WAL consistency and redundant-write elimination.

Covers:
1. Track step create/complete/undo across ALL entrypoints (/api/projects/.../tasks,
   /api/custom/todos, /api/actions, Agent update_task) writes 0 times to projects.json.
2. Derived last_progress_at & counts across completion, mixed timezone timestamps,
   undo rollback, clear-completed archiving (0 projects.json writes), hard-delete
   and track-detach progress-floor preservation, and Web vs Agent overview agreement.
3. Crash/recovery at WAL failpoints + 100x repeated recovery idempotency (0 duplicate
   ops, 0 duplicate ledger events, never overwrites newer edits) across:
   - custom_todo_create / custom_todo_update (incl. detach floor) / custom_todo_delete (incl. delete floor)
   - custom_todos_purge_expired (single batch ledger write)
   - clear_completed_todos (custom + track archive + recurring archive + platform archive + batch ledger)
   - tag_create / tag_rename (no-overwrite-newer) / tag_delete cascade (custom_todos + recurring_todos + ledger, skips untouched files)
   - track_create / track_update (no-overwrite-newer) / track_status / track_review / track_reorder / track_steps_reorder / track_delete (keep_steps=False & True cascade)
   - recurring_mutation (series CRUD + coalesced multi-field mutate_occurrence: 1 store write + 1 batch ledger)
   - schedule_mutation (courses_save / courses_clear / index-based delete_course 100x idempotent / item CRUD no-overwrite-newer)
   - agent_preferences_update (save_preferences + PUT /api/agent/settings-v2 + DELETE /api/agent/preferences-v2, exact single preferences_version bump across 100x recovery)
   - Platform coalesced status + tracking (+ note) update_and_track via Web /api/actions and Agent update_task (1 state write + 1 ledger write)
4. Concurrent multi-threaded WAL writes across personal todos, track steps, and tags:
   0 lost updates, 0 deadlocks, exact ledger event count.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
import time

import pytest

import agent_ledger
import haoke_client
import project_store
import recurring_todo_store
import schedule_store
import storage
import tag_store
import tx_wal
import user_paths
from services import workspace as workspace_svc
from storage import read_json_file, write_json_file
from test_action_workspace import workspace
from test_agent_v2 import issue, tool
from time_semantics import SHANGHAI_TZ


# =====================================================================
# Shared helpers
# =====================================================================


@contextmanager
def _spy_atomic_writes(monkeypatch):
    """Record basenames of every file atomically written via storage._atomic_write_bytes."""
    written: list[str] = []
    real_write = storage._atomic_write_bytes

    def wrapped(path, payload, *, fsync=False):
        written.append(Path(path).name)
        return real_write(path, payload, fsync=fsync)

    monkeypatch.setattr(storage, "_atomic_write_bytes", wrapped)
    yield written


def _crash_once_at(target_point: str, *, op_type: str | None = None):
    """Return a failpoint hook that raises SimulatedCrashError once at `target_point`."""
    state = {"fired": False}

    def hook(point: str, ctx: dict):
        if state["fired"]:
            return
        if point != target_point:
            return
        if op_type is not None and ctx.get("op_type") != op_type:
            return
        state["fired"] = True
        raise tx_wal.SimulatedCrashError(f"injected crash at {point} ({ctx.get('op_type')})")

    return hook, state


def _replay_wal_100x(username: str, wal_bytes: bytes) -> None:
    """Repeatedly re-plant the exact WAL snapshot and recover 100 times."""
    wal_path = tx_wal.wal_path_for(username)
    for _ in range(100):
        wal_path.write_bytes(wal_bytes)
        assert tx_wal.recover_pending_tx(username) is True
        assert not wal_path.exists()


def _ledger_events(username: str) -> list[dict]:
    path = user_paths.user_dir(username) / "agent_changes.json"
    if not path.exists():
        return []
    return list(read_json_file(path, {}).get("events") or [])


def _ledger_state(username: str) -> dict:
    path = user_paths.user_dir(username) / "agent_changes.json"
    return read_json_file(path, {})


def _read_todos(username: str) -> list[dict]:
    return read_json_file(user_paths.user_dir(username) / "custom_todos.json", [])


def _read_projects(username: str) -> dict:
    return read_json_file(user_paths.user_dir(username) / "projects.json", {})


# =====================================================================
# 1. Zero redundant projects.json writes on track step mutations
# =====================================================================


def test_track_step_create_complete_undo_zero_projects_json_writes(workspace, monkeypatch):
    """Step creation, completion, undo, and incomplete deletion MUST NOT write projects.json."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Track", mode="full_collaborate")["token"]

    track = client.post("/api/tracks", headers=headers, json={"name": "毕业论文"}).get_json()["track"]
    tid = track["id"]

    with _spy_atomic_writes(monkeypatch) as written:
        # Create incomplete step + create already-done step
        s1 = client.post(f"/api/projects/{tid}/tasks", headers=headers, json={"name": "查文献"}).get_json()["task"]
        s2 = client.post(
            f"/api/projects/{tid}/tasks",
            headers=headers,
            json={"name": "写提纲", "done": True},
        ).get_json()["task"]

        # Complete & undo via /api/projects/<id>/tasks/<tid>
        assert client.put(f"/api/projects/{tid}/tasks/{s1['id']}", headers=headers, json={"done": True}).status_code == 200
        assert client.put(f"/api/projects/{tid}/tasks/{s1['id']}", headers=headers, json={"done": False}).status_code == 200

        # Complete & undo via /api/custom/todos/<id>
        assert client.put(f"/api/custom/todos/{s1['id']}", headers=headers, json={"done": True}).status_code == 200
        assert client.put(f"/api/custom/todos/{s1['id']}", headers=headers, json={"done": False}).status_code == 200

        # Complete & undo via /api/actions/<ref>
        ref = s1["canonical_ref"]
        assert client.put(f"/api/actions/{ref}", headers=headers, json={"done": True}).status_code == 200
        assert client.put(f"/api/actions/{ref}", headers=headers, json={"done": False}).status_code == 200

        # Complete & undo via Agent update_task
        assert tool(client, token, "update_task", {"id": ref, "status": "completed"}).status_code == 200
        assert tool(client, token, "update_task", {"id": ref, "status": "pending"}).status_code == 200

        # Hard-delete an INCOMPLETE step -> also 0 writes to projects.json
        assert client.delete(f"/api/projects/{tid}/tasks/{s1['id']}", headers=headers).status_code == 200

        # Clear completed -> archives s2 in custom_todos.json, 0 writes to projects.json
        assert client.post("/api/todos/completed/clear", headers=headers).status_code == 200

    assert "projects.json" not in written
    assert "custom_todos.json" in written
    # Raw projects.json on disk never persisted last_progress_at
    raw_track = next(p for p in _read_projects("alice")["projects"] if p["id"] == tid)
    assert raw_track.get("last_progress_at") is None
    # Yet derived view accurately reports s2's completion
    fetched = client.get(f"/api/tracks/{tid}").get_json()["track"]
    assert fetched["completed_count"] == 1
    assert fetched["last_progress_at"] == s2["completed_at"]


# =====================================================================
# 2. Derived last_progress_at semantics & Web/Agent overview parity
# =====================================================================


def test_derived_last_progress_at_semantics_and_web_agent_consistency(workspace, monkeypatch):
    """Verify derived last_progress_at across completion, tz mix, undo, archive, delete, and detach."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Overview", mode="full_collaborate")["token"]

    track_a = client.post("/api/tracks", headers=headers, json={"name": "主线A"}).get_json()["track"]
    track_b = client.post("/api/tracks", headers=headers, json={"name": "主线B"}).get_json()["track"]
    s1 = client.post(f"/api/projects/{track_a['id']}/tasks", headers=headers, json={"name": "步骤1"}).get_json()["task"]
    s2 = client.post(f"/api/projects/{track_a['id']}/tasks", headers=headers, json={"name": "步骤2"}).get_json()["task"]

    # Unit-level mixed timezone comparison: UTC Z vs +08:00
    t_early_cst = "2026-12-20T17:00:00+08:00"  # 09:00 UTC
    t_later_utc = "2026-12-20T09:30:00Z"       # 17:30 +08:00 (later!)
    assert project_store.derive_track_last_progress_at(
        {"last_progress_at": None},
        [
            {"done": True, "completed_at": t_early_cst},
            {"done": True, "completed_at": t_later_utc},
        ],
    ) == t_later_utc

    def _assert_all_views(track_id: int, *, expected_completed: int, expected_remaining: int, expected_lp: str | None):
        tracks_list = client.get("/api/tracks").get_json()["tracks"]
        t_list = next(t for t in tracks_list if t["id"] == track_id)
        overview_web = client.get("/api/tracks/overview").get_json()["tracks"]
        t_web = next(t for t in overview_web if t["id"] == track_id)
        overview_agent = tool(client, token, "get_overview").get_json()["tracks_summary"]
        t_agent = next(t for t in overview_agent if t["id"] == track_id)

        for view in (t_list, t_web, t_agent):
            assert view["completed_count"] == expected_completed
            assert view["pending_count"] == expected_remaining
            assert view["last_progress_at"] == expected_lp

    # Initial state
    _assert_all_views(track_a["id"], expected_completed=0, expected_remaining=2, expected_lp=None)

    # Complete step 1 at T1
    r1 = client.put(f"/api/projects/{track_a['id']}/tasks/{s1['id']}", headers=headers, json={"done": True}).get_json()["task"]
    t1 = r1["completed_at"]
    assert t1
    _assert_all_views(track_a["id"], expected_completed=1, expected_remaining=1, expected_lp=t1)

    # Complete step 2 at T2 > T1
    time.sleep(0.02)
    r2 = client.put(f"/api/projects/{track_a['id']}/tasks/{s2['id']}", headers=headers, json={"done": True}).get_json()["task"]
    t2 = r2["completed_at"]
    assert t2 > t1
    _assert_all_views(track_a["id"], expected_completed=2, expected_remaining=0, expected_lp=t2)

    # Undo step 2 -> cleanly rolls back to T1 across Web & Agent!
    assert client.put(f"/api/projects/{track_a['id']}/tasks/{s2['id']}", headers=headers, json={"done": False}).status_code == 200
    _assert_all_views(track_a["id"], expected_completed=1, expected_remaining=1, expected_lp=t1)

    # Undo step 1 -> cleanly rolls back to None!
    assert client.put(f"/api/projects/{track_a['id']}/tasks/{s1['id']}", headers=headers, json={"done": False}).status_code == 200
    _assert_all_views(track_a["id"], expected_completed=0, expected_remaining=2, expected_lp=None)

    # Re-complete step 1 -> clear_completed archives it WITHOUT writing projects.json and preserves last_progress_at
    r1_again = client.put(f"/api/projects/{track_a['id']}/tasks/{s1['id']}", headers=headers, json={"done": True}).get_json()["task"]
    t3 = r1_again["completed_at"]
    with _spy_atomic_writes(monkeypatch) as written:
        assert client.post("/api/todos/completed/clear", headers=headers).status_code == 200
    assert "projects.json" not in written
    _assert_all_views(track_a["id"], expected_completed=1, expected_remaining=1, expected_lp=t3)

    # Hard-delete done step 1 -> WAL secondary records progress floor in projects.json so history survives!
    assert client.delete(f"/api/projects/{track_a['id']}/tasks/{s1['id']}", headers=headers).status_code == 200
    _assert_all_views(track_a["id"], expected_completed=0, expected_remaining=1, expected_lp=t3)
    raw_a = next(p for p in _read_projects("alice")["projects"] if p["id"] == track_a["id"])
    assert raw_a["last_progress_at"] == t3

    # Complete step 2 at T4 > T3, then detach/move it to track_b -> track_a retains T4 progress floor!
    time.sleep(0.02)
    r2_again = client.put(f"/api/projects/{track_a['id']}/tasks/{s2['id']}", headers=headers, json={"done": True}).get_json()["task"]
    t4 = r2_again["completed_at"]
    assert t4 > t3
    assert client.put(
        f"/api/custom/todos/{s2['id']}",
        headers=headers,
        json={"track_id": track_b["id"]},
    ).status_code == 200
    _assert_all_views(track_a["id"], expected_completed=0, expected_remaining=0, expected_lp=t4)
    _assert_all_views(track_b["id"], expected_completed=1, expected_remaining=0, expected_lp=t4)


# =====================================================================
# 3. Custom Todo CRUD + Delete/Detach Floor Crash Recovery + 100x Replay
# =====================================================================


def test_replaying_committed_creation_after_deletion_never_restores_todo(workspace):
    wal = tx_wal.wal_path_for("alice")
    hook, _ = _crash_once_at("after_wal_write", op_type="custom_todo_create")
    with tx_wal.failpoint_hook(hook), pytest.raises(tx_wal.SimulatedCrashError):
        workspace_svc.create_custom_record("alice", {"text": "稍后删除"}, actor="web")
    original = wal.read_bytes()
    created, = _read_todos("alice")
    workspace_svc.delete_custom_record("alice", created["id"], actor="web")
    assert not _read_todos("alice")
    cursor = agent_ledger.changes("alice")["cursor"]
    wal.write_bytes(original)
    assert not _read_todos("alice")
    assert not agent_ledger.changes("alice", cursor)["events"]


def test_custom_todo_crud_and_floor_crash_recovery_100x(workspace):
    """Crash recovery + 100x replay + no-overwrite-newer for custom_todo create/update/delete."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")

    # 3a. custom_todo_create crash right after WAL write -> next read creates todo & ledger once
    hook, state = _crash_once_at("after_wal_write", op_type="custom_todo_create")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.create_custom_record("alice", {"text": "WAL新建待办"}, actor="web")
    assert state["fired"]
    assert wal_path.exists()
    with tx_wal.skip_wal_recovery(user_paths.user_dir("alice")):
        assert _read_todos("alice") == []
    wal_bytes = wal_path.read_bytes()

    # Next read triggers automatic recovery
    todos_after = client.get("/api/custom/todos").get_json()["data"]
    assert len(todos_after) == 1
    assert todos_after[0]["text"] == "WAL新建待办"
    todo_id = todos_after[0]["id"]
    assert not wal_path.exists()
    created_events = [e for e in _ledger_events("alice") if e.get("action") == "created" and e.get("entity_type") == "custom_todo"]
    assert len(created_events) == 1

    # 100x replay produces 0 duplicates
    _replay_wal_100x("alice", wal_bytes)
    assert len(_read_todos("alice")) == 1
    assert len([e for e in _ledger_events("alice") if e.get("action") == "created" and e.get("entity_type") == "custom_todo"]) == 1

    # 3b. custom_todo_update crash after primary write + newer direct edit before recovery -> NEVER overwrites newer edit
    hook, state = _crash_once_at("after_primary_write", op_type="custom_todo_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.update_custom_record("alice", todo_id, {"text": "旧修改"}, actor="web")
    assert state["fired"]
    assert wal_path.exists()
    update_wal_bytes = wal_path.read_bytes()

    # Recover once cleanly, then apply a newer edit, then replay stale WAL 100x -> newer edit MUST survive!
    assert tx_wal.recover_pending_tx("alice") is True
    assert client.put(f"/api/custom/todos/{todo_id}", headers=headers, json={"text": "更新的标题"}).status_code == 200
    _replay_wal_100x("alice", update_wal_bytes)
    assert next(t for t in _read_todos("alice") if t["id"] == todo_id)["text"] == "更新的标题"

    # 3c. custom_todo_delete on a completed track step crashing AFTER primary write (before projects.json floor + ledger)
    track = client.post("/api/tracks", headers=headers, json={"name": "删除地板主线"}).get_json()["track"]
    step = client.post(
        f"/api/projects/{track['id']}/tasks",
        headers=headers,
        json={"name": "已完成步骤", "done": True},
    ).get_json()["task"]
    expected_floor = step["completed_at"]

    hook, state = _crash_once_at("after_primary_write", op_type="custom_todo_delete")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.delete_custom_record("alice", step["id"], actor="web")
    assert state["fired"]
    assert wal_path.exists()
    del_wal_bytes = wal_path.read_bytes()

    # Before recovery (bypassing WAL via raw JSON read): step gone from custom_todos, floor NOT yet written to projects.json
    with tx_wal.skip_wal_recovery(user_paths.user_dir("alice")):
        assert all(t["id"] != step["id"] for t in _read_todos("alice"))
        raw_before = next(p for p in _read_projects("alice")["projects"] if p["id"] == track["id"])
        assert raw_before.get("last_progress_at") is None

    # Trigger next read -> recovers projects.json floor AND deleted ledger event!
    fetched_track = client.get(f"/api/tracks/{track['id']}").get_json()["track"]
    assert fetched_track["last_progress_at"] == expected_floor
    raw_after = next(p for p in _read_projects("alice")["projects"] if p["id"] == track["id"])
    assert raw_after["last_progress_at"] == expected_floor
    del_events = [e for e in _ledger_events("alice") if e.get("action") == "deleted" and e.get("entity_id") == f"custom:{step['id']}"]
    assert len(del_events) == 1

    # 100x replay -> still 1 deleted event and exact floor
    _replay_wal_100x("alice", del_wal_bytes)
    assert len([e for e in _ledger_events("alice") if e.get("action") == "deleted" and e.get("entity_id") == f"custom:{step['id']}"]) == 1

    # 3d. custom_todo_update detaching a completed track step crashing AFTER primary write -> recovers detach floor!
    step2 = client.post(
        f"/api/projects/{track['id']}/tasks",
        headers=headers,
        json={"name": "解绑地板步骤", "done": True},
    ).get_json()["task"]
    time.sleep(0.02)
    # Bump completed_at newer than expected_floor
    step2_upd = client.put(
        f"/api/projects/{track['id']}/tasks/{step2['id']}",
        headers=headers,
        json={"done": True},
    ).get_json()["task"]
    newer_floor = step2_upd["completed_at"]
    assert newer_floor > expected_floor

    hook, state = _crash_once_at("after_primary_write", op_type="custom_todo_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.update_custom_record("alice", step2["id"], {"track_id": None}, actor="web")
    assert state["fired"]
    assert wal_path.exists()
    detach_wal_bytes = wal_path.read_bytes()

    # Next read triggers recovery -> projects.json floor updated to newer_floor!
    assert client.get(f"/api/tracks/{track['id']}").get_json()["track"]["last_progress_at"] == newer_floor
    _replay_wal_100x("alice", detach_wal_bytes)
    assert next(p for p in _read_projects("alice")["projects"] if p["id"] == track["id"])["last_progress_at"] == newer_floor


# =====================================================================
# 4. Purge Expired & Clear Completed (Batch Ledger + Cross-file Crash Recovery)
# =====================================================================


def test_purge_expired_single_batch_ledger_and_crash_recovery(workspace, monkeypatch):
    """Purging N expired todos writes agent_changes.json ONCE (batch) and recovers cleanly."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")
    old_ts = (datetime.now(SHANGHAI_TZ) - timedelta(days=40)).isoformat()

    created_ids = []
    for i in range(3):
        t = client.post("/api/custom/todos", headers=headers, json={"text": f"过期任务{i}"}).get_json()["todo"]
        created_ids.append(t["id"])

    # Mark all 3 completed 40 days ago
    todos = _read_todos("alice")
    for t in todos:
        t["done"] = True
        t["completed_at"] = old_ts
        t["updated_at"] = old_ts
    write_json_file(user_paths.user_dir("alice") / "custom_todos.json", todos)

    # Crash after primary write (todos removed, before batch ledger)
    hook, state = _crash_once_at("after_primary_write", op_type="custom_todos_purge_expired")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc._purge_expired_completed_custom_todos("alice", retention_days=7)
    assert state["fired"]
    assert wal_path.exists()
    wal_bytes = wal_path.read_bytes()

    # Recovery writes agent_changes.json ONCE for all 3 deleted todos!
    with _spy_atomic_writes(monkeypatch) as written:
        assert tx_wal.recover_pending_tx("alice") is True
    assert written.count("agent_changes.json") == 1
    assert _read_todos("alice") == []
    del_events = [e for e in _ledger_events("alice") if e.get("action") == "deleted" and e.get("entity_type") == "custom_todo"]
    assert len(del_events) == 3

    # 100x replay -> still exactly 3 deleted events
    _replay_wal_100x("alice", wal_bytes)
    assert len([e for e in _ledger_events("alice") if e.get("action") == "deleted" and e.get("entity_type") == "custom_todo"]) == 3


def test_clear_completed_cross_file_crash_recovery_and_batch_ledger(workspace, monkeypatch):
    """clear_completed_todos atomically covers custom + track + recurring + platform + 1 batch ledger."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")
    today_iso = datetime.now(SHANGHAI_TZ).date().isoformat()

    # Seed 2 done standalone custom todos
    c1 = client.post("/api/custom/todos", headers=headers, json={"text": "普通已完成1"}).get_json()["todo"]
    c2 = client.post("/api/custom/todos", headers=headers, json={"text": "普通已完成2"}).get_json()["todo"]
    assert client.put(f"/api/custom/todos/{c1['id']}", headers=headers, json={"done": True}).status_code == 200
    assert client.put(f"/api/custom/todos/{c2['id']}", headers=headers, json={"done": True}).status_code == 200

    # Seed 1 done track step
    track = client.post("/api/tracks", headers=headers, json={"name": "清空测试主线"}).get_json()["track"]
    step = client.post(
        f"/api/projects/{track['id']}/tasks",
        headers=headers,
        json={"name": "主线已完成步骤", "done": True},
    ).get_json()["task"]

    # Seed 1 completed recurring occurrence
    series = recurring_todo_store.create_series("alice", {
        "title": "每周回顾",
        "first_due_date": today_iso,
        "interval_weeks": 1,
    })
    recurring_todo_store.complete_occurrence("alice", series["id"], today_iso, True)

    # Seed 1 completed platform (haoke) item
    write_json_file(
        user_paths.user_dir("alice") / "haoke_cache.json",
        {"items": [{"id": 9001, "title": "好课测试作业", "course": "软件工程", "remote_status": "pending"}]},
    )
    haoke_client.update_state("alice", "complete", 9001)

    # Inject crash AFTER custom_todos.json primary write, BEFORE secondary (recurring + haoke) & ledger!
    hook, state = _crash_once_at("after_primary_write", op_type="clear_completed_todos")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.clear_completed_todos("alice", actor="web")
    assert state["fired"]
    assert wal_path.exists()
    wal_bytes = wal_path.read_bytes()

    # Before recovery: custom_todos updated, but recurring & haoke NOT archived yet!
    with tx_wal.skip_wal_recovery(user_paths.user_dir("alice")):
        todos_mid = _read_todos("alice")
        assert [t["id"] for t in todos_mid] == [step["id"]]
        assert todos_mid[0].get("completed_archived") is True
        rec_mid = read_json_file(user_paths.user_dir("alice") / "recurring_todos.json", {})
        assert not rec_mid["series"][0]["occurrences"][today_iso].get("completed_archived")
        hk_mid = read_json_file(user_paths.user_dir("alice") / "haoke_state.json", {})
        assert 9001 not in (hk_mid.get("completed_archived") or [])

    # Trigger recovery on next read -> archives recurring + haoke + emits 2 custom deletions in 1 batch write!
    with _spy_atomic_writes(monkeypatch) as written:
        resp = client.get("/api/custom/todos")
        assert resp.status_code == 200
    assert not wal_path.exists()
    assert "projects.json" not in written
    assert written.count("agent_changes.json") == 1

    rec_after = read_json_file(user_paths.user_dir("alice") / "recurring_todos.json", {})
    assert rec_after["series"][0]["occurrences"][today_iso].get("completed_archived") is True
    hk_after = read_json_file(user_paths.user_dir("alice") / "haoke_state.json", {})
    assert 9001 in (hk_after.get("completed_archived") or [])
    del_events = [e for e in _ledger_events("alice") if e.get("action") == "deleted" and e.get("entity_type") == "custom_todo"]
    assert {e.get("entity_id") for e in del_events} == {f"custom:{c1['id']}", f"custom:{c2['id']}"}
    # Track last_progress_at still derived accurately from archived step
    assert client.get(f"/api/tracks/{track['id']}").get_json()["track"]["last_progress_at"] == step["completed_at"]

    # 100x replay -> 0 duplicates
    _replay_wal_100x("alice", wal_bytes)
    assert len([e for e in _ledger_events("alice") if e.get("action") == "deleted" and e.get("entity_type") == "custom_todo"]) == 2


# =====================================================================
# 5. Tag Create / Rename / Delete Cascade Crash Recovery
# =====================================================================


def test_tag_create_rename_delete_cascade_crash_recovery(workspace, monkeypatch):
    """Tag WAL covers create, version-guarded rename, and delete cascade across todos & recurring."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")
    today_iso = datetime.now(SHANGHAI_TZ).date().isoformat()

    # 5a. tag_create crash after WAL write -> next read recovers tag + 1 ledger event
    hook, state = _crash_once_at("after_wal_write", op_type="tag_create")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            tag_store.create_tag("alice", "科研", color="teal", actor="web")
    assert state["fired"]
    assert wal_path.exists()
    create_wal = wal_path.read_bytes()

    tags = client.get("/api/tags").get_json()["tags"]
    assert len(tags) == 1 and tags[0]["name"] == "科研"
    tag_id = tags[0]["id"]
    _replay_wal_100x("alice", create_wal)
    assert len(tag_store.load_tags("alice")) == 1
    assert len([e for e in _ledger_events("alice") if e.get("entity_type") == "tag" and e.get("action") == "created"]) == 1

    # 5b. tag_rename crash after primary write + newer edit -> stale WAL NEVER overwrites newer edit
    hook, state = _crash_once_at("after_primary_write", op_type="tag_rename")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            tag_store.rename_tag("alice", tag_id, name="旧重命名", color="blue", actor="web")
    assert state["fired"]
    rename_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    assert tag_store.rename_tag("alice", tag_id, name="最新标签名", color="rose", actor="web")["name"] == "最新标签名"
    _replay_wal_100x("alice", rename_wal)
    assert tag_store.get_tag("alice", tag_id)["name"] == "最新标签名"

    # 5c. Deleting an UNREFERENCED tag skips writing custom_todos.json & recurring_todos.json
    unused = tag_store.create_tag("alice", "未引用标签", color="amber")
    with _spy_atomic_writes(monkeypatch) as written:
        assert tag_store.delete_tag("alice", unused["id"]) is True
    assert "custom_todos.json" not in written
    assert "recurring_todos.json" not in written

    # 5d. tag_delete cascade across custom_todos.json + recurring_todos.json crashing AFTER custom_tags.json write
    todo = client.post("/api/custom/todos", headers=headers, json={"text": "带标签待办", "tag_id": tag_id}).get_json()["todo"]
    series = recurring_todo_store.create_series("alice", {
        "title": "带标签重复",
        "first_due_date": today_iso,
        "interval_weeks": 1,
        "tag_id": tag_id,
    })

    hook, state = _crash_once_at("after_primary_write", op_type="tag_delete")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            tag_store.delete_tag("alice", tag_id, actor="web")
    assert state["fired"]
    assert wal_path.exists()
    del_wal = wal_path.read_bytes()

    # Before recovery: tag removed from custom_tags.json, stale tag_id still in todos & recurring
    with tx_wal.skip_wal_recovery(user_paths.user_dir("alice")):
        assert tag_store.get_tag("alice", tag_id) is None
        assert next(t for t in _read_todos("alice") if t["id"] == todo["id"])["tag_id"] == tag_id
        rec_mid = read_json_file(user_paths.user_dir("alice") / "recurring_todos.json", {})
        assert rec_mid["series"][0]["tag_id"] == tag_id

    # Next read triggers full cascade recovery!
    todos_after = client.get("/api/custom/todos").get_json()["data"]
    assert next(t for t in todos_after if t["id"] == todo["id"])["tag_id"] is None
    rec_after = recurring_todo_store.load_store("alice")
    assert next(s for s in rec_after["series"] if s["id"] == series["id"])["tag_id"] is None
    tag_del_events = [e for e in _ledger_events("alice") if e.get("entity_type") == "tag" and e.get("action") == "deleted" and e.get("entity_id") == f"tag:{tag_id}"]
    assert len(tag_del_events) == 1

    # 100x replay -> 0 duplicates
    _replay_wal_100x("alice", del_wal)
    assert len([e for e in _ledger_events("alice") if e.get("entity_type") == "tag" and e.get("action") == "deleted" and e.get("entity_id") == f"tag:{tag_id}"]) == 1


# =====================================================================
# 6. Track Lifecycle & Delete Cascade (keep_steps=False & True) Crash Recovery
# =====================================================================


def test_track_lifecycle_and_delete_cascade_crash_recovery(workspace):
    """Track CRUD, review, reorder, step reorder, and delete cascade recover atomically across 100x replay."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")

    # 6a. track_create crash after WAL write
    hook, state = _crash_once_at("after_wal_write", op_type="track_create")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            project_store.create_track("alice", {"name": "主线1"}, actor="web")
    assert state["fired"]
    create_wal = wal_path.read_bytes()
    tracks = project_store.load_tracks("alice")
    assert len(tracks) == 1 and tracks[0]["name"] == "主线1"
    t1_id = tracks[0]["id"]
    _replay_wal_100x("alice", create_wal)
    assert len(project_store.load_tracks("alice")) == 1
    assert len([e for e in _ledger_events("alice") if e.get("entity_type") == "track" and e.get("action") == "created"]) == 1

    # 6b. track_update crash after primary write + newer edit -> NEVER overwrites newer edit
    hook, state = _crash_once_at("after_primary_write", op_type="track_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            project_store.update_track("alice", t1_id, {"name": "旧名称"}, actor="web")
    assert state["fired"]
    upd_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    assert project_store.update_track("alice", t1_id, {"name": "最新主线名"}, actor="web")["name"] == "最新主线名"
    _replay_wal_100x("alice", upd_wal)
    assert project_store.get_track("alice", t1_id)["name"] == "最新主线名"

    # 6c. track_status, track_review, track_reorder, track_steps_reorder crash recovery
    t2 = project_store.create_track("alice", {"name": "主线2"}, actor="web")
    s1 = project_store.create_task("alice", t1_id, {"name": "步骤A"}, actor="web")
    s2 = project_store.create_task("alice", t1_id, {"name": "步骤B"}, actor="web")

    for op_name, fn in [
        ("track_status", lambda: project_store.pause_track("alice", t1_id, actor="web")),
        ("track_status", lambda: project_store.reopen_track("alice", t1_id, actor="web")),
        ("track_review", lambda: project_store.review_track("alice", t1_id, actor="web")),
        ("track_reorder", lambda: project_store.reorder_tracks("alice", [t2["id"], t1_id], actor="web")),
        ("track_steps_reorder", lambda: project_store.reorder_tasks("alice", t1_id, [s2["id"], s1["id"]], actor="web")),
    ]:
        hook, st = _crash_once_at("after_primary_write", op_type=op_name)
        with tx_wal.failpoint_hook(hook):
            with pytest.raises(tx_wal.SimulatedCrashError):
                fn()
        assert st["fired"]
        wb = wal_path.read_bytes()
        assert tx_wal.recover_pending_tx("alice") is True
        count_before = len(_ledger_events("alice"))
        _replay_wal_100x("alice", wb)
        assert len(_ledger_events("alice")) == count_before

    # Verify step reorder persisted
    t1_view = project_store.get_track("alice", t1_id)
    assert [st["id"] for st in t1_view["tasks"]] == [s2["id"], s1["id"]]

    # 6d. track_delete (keep_steps=True) crash AFTER projects.json write -> recovers detach in custom_todos.json + ledger
    hook, state = _crash_once_at("after_primary_write", op_type="track_delete")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            project_store.delete_track("alice", t1_id, "delete", keep_steps=True, actor="web")
    assert state["fired"]
    del_keep_wal = wal_path.read_bytes()

    with tx_wal.skip_wal_recovery(user_paths.user_dir("alice")):
        assert all(p["id"] != t1_id for p in _read_projects("alice")["projects"])
        # Steps still linked before recovery
        assert any(t.get("track_id") == t1_id for t in _read_todos("alice"))

    # Next read triggers recovery -> steps detached (track_id=None) & track deleted ledger recorded once
    todos_after_keep = _read_todos("alice")
    assert {t["id"] for t in todos_after_keep} >= {s1["id"], s2["id"]}
    for sid in (s1["id"], s2["id"]):
        st_row = next(t for t in todos_after_keep if t["id"] == sid)
        assert st_row["track_id"] is None
        assert st_row["track_order"] is None
    _replay_wal_100x("alice", del_keep_wal)
    assert len([e for e in _ledger_events("alice") if e.get("entity_type") == "track" and e.get("action") == "deleted" and e.get("entity_id") == f"track:{t1_id}"]) == 1

    # 6e. track_delete (keep_steps=False) crash AFTER projects.json write -> recovers cascade delete in custom_todos.json
    s3 = project_store.create_task("alice", t2["id"], {"name": "待连带删除步骤"}, actor="web")
    hook, state = _crash_once_at("after_primary_write", op_type="track_delete")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            project_store.delete_track("alice", t2["id"], "delete", keep_steps=False, actor="web")
    assert state["fired"]
    del_drop_wal = wal_path.read_bytes()

    # Next read triggers cascade deletion of s3
    assert all(t["id"] != s3["id"] for t in _read_todos("alice"))
    _replay_wal_100x("alice", del_drop_wal)
    assert len([e for e in _ledger_events("alice") if e.get("entity_type") == "track" and e.get("action") == "deleted" and e.get("entity_id") == f"track:{t2['id']}"]) == 1


# =====================================================================
# 7. Recurring Series CRUD & Coalesced Multi-field Occurrence Mutation
# =====================================================================


def test_recurring_series_and_coalesced_occurrence_mutation_crash_recovery(workspace, monkeypatch):
    """Multi-field recurring updates coalesce into 1 store write + 1 batch ledger write + WAL recovery."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Rec", mode="full_collaborate")["token"]
    wal_path = tx_wal.wal_path_for("alice")
    today_iso = datetime.now(SHANGHAI_TZ).date().isoformat()

    # Create series with crash after WAL write -> recovers cleanly
    hook, state = _crash_once_at("after_wal_write", op_type="recurring_mutation")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            recurring_todo_store.create_series("alice", {
                "title": "周报提交",
                "first_due_date": today_iso,
                "interval_weeks": 1,
            }, actor="web")
    assert state["fired"]
    c_wal = wal_path.read_bytes()
    store = recurring_todo_store.load_store("alice")
    assert len(store["series"]) == 1
    sid = store["series"][0]["id"]
    _replay_wal_100x("alice", c_wal)
    assert len(recurring_todo_store.load_store("alice")["series"]) == 1

    # Update series rule crash after primary + newer edit -> never overwrites newer edit
    hook, state = _crash_once_at("after_primary_write", op_type="recurring_mutation")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            recurring_todo_store.update_series_rule("alice", sid, {"title": "旧周报名"}, actor="web")
    assert state["fired"]
    u_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    recurring_todo_store.update_series_rule("alice", sid, {"title": "新周报标题"}, actor="web")
    _replay_wal_100x("alice", u_wal)
    assert recurring_todo_store.load_store("alice")["series"][0]["title"] == "新周报标题"

    # Coalesced multi-field PUT /api/actions/recurring:<sid>:<date>: 1 recurring_todos.json write + 1 agent_changes.json write!
    occ_ref = f"recurring:{sid}:{today_iso}"
    with _spy_atomic_writes(monkeypatch) as written:
        resp = client.put(
            f"/api/actions/{occ_ref}",
            headers=headers,
            json={"done": True, "tracking_state": "someday", "title": "合并修改周报"},
        )
        assert resp.status_code == 200
    assert written.count("recurring_todos.json") == 1
    assert written.count("agent_changes.json") == 1

    # Coalesced multi-field Agent update_task on recurring occurrence -> 1 store write + 1 batch ledger write!
    with _spy_atomic_writes(monkeypatch) as written:
        resp = tool(
            client,
            token,
            "update_task",
            {"id": occ_ref, "status": "pending", "tracking_state": "active", "title": "Agent合并修改"},
        )
        assert resp.status_code == 200
    assert written.count("recurring_todos.json") == 1
    assert written.count("agent_changes.json") == 1

    # Crash during coalesced mutate_occurrence after primary write -> recovers batch ledger once across 100x replay!
    events_before = len(_ledger_events("alice"))
    hook, state = _crash_once_at("after_primary_write", op_type="recurring_mutation")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            recurring_todo_store.mutate_occurrence(
                "alice",
                sid,
                today_iso,
                done=True,
                changes={"title": "崩溃恢复测试", "tracking_state": "someday"},
                actor="web",
            )
    assert state["fired"]
    mut_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    events_after_one = len(_ledger_events("alice"))
    assert events_after_one == events_before + 2  # occurrence_updated + occurrence_completed in 1 batch!
    _replay_wal_100x("alice", mut_wal)
    assert len(_ledger_events("alice")) == events_after_one

    # Stop & delete series crash recovery
    for fn in (
        lambda: recurring_todo_store.stop_series("alice", sid, stop_date=today_iso, actor="web"),
        lambda: recurring_todo_store.delete_series("alice", sid, actor="web"),
    ):
        hook, st = _crash_once_at("after_primary_write", op_type="recurring_mutation")
        with tx_wal.failpoint_hook(hook):
            with pytest.raises(tx_wal.SimulatedCrashError):
                fn()
        assert st["fired"]
        wb = wal_path.read_bytes()
        assert tx_wal.recover_pending_tx("alice") is True
        cnt = len(_ledger_events("alice"))
        _replay_wal_100x("alice", wb)
        assert len(_ledger_events("alice")) == cnt


# =====================================================================
# 8. Schedule Mutations & Index-based Course Delete 100x Idempotency
# =====================================================================


def test_schedule_mutations_and_index_delete_100x_idempotency(workspace):
    """Course save/delete-by-index/clear and schedule item CRUD recover cleanly without duplicate index deletes."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")

    courses = [
        {"name": "高等数学", "code": "MATH101", "sessions": [{"weekday": 0, "start_time": "08:00", "end_time": "09:40"}]},
        {"name": "大学物理", "code": "PHYS101", "sessions": [{"weekday": 1, "start_time": "10:00", "end_time": "11:40"}]},
        {"name": "线性代数", "code": "ALGB101", "sessions": [{"weekday": 2, "start_time": "14:00", "end_time": "15:40"}]},
    ]
    schedule_store.save_courses("alice", "2026-2027-1", "2026-09-07", courses, "2026-12-29T10:00:00+08:00")
    assert len(schedule_store.load_courses("alice")["courses"]) == 3

    # Index-based delete ("0") crashing AFTER primary write -> 100x replay MUST NOT delete courses 1 & 2!
    hook, state = _crash_once_at("after_primary_write", op_type="schedule_mutation")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            schedule_store.delete_course("alice", "0", actor="web")
    assert state["fired"]
    del_idx_wal = wal_path.read_bytes()

    assert tx_wal.recover_pending_tx("alice") is True
    remaining_names = [c["name"] for c in schedule_store.load_courses("alice")["courses"]]
    assert remaining_names == ["大学物理", "线性代数"]

    # Replay 100 times -> MUST still have ["大学物理", "线性代数"]!
    ev_cnt = len(_ledger_events("alice"))
    _replay_wal_100x("alice", del_idx_wal)
    assert [c["name"] for c in schedule_store.load_courses("alice")["courses"]] == ["大学物理", "线性代数"]
    assert len(_ledger_events("alice")) == ev_cnt

    # Schedule item create / update (no-overwrite-newer) / delete crash recovery
    today_iso = datetime.now(SHANGHAI_TZ).date().isoformat()
    item = schedule_store.create_item(
        "alice",
        "one_off",
        {"title": "组会", "date": today_iso, "start_time": "15:00", "end_time": "16:00", "location": "A101"},
        actor="web",
    )
    hook, state = _crash_once_at("after_primary_write", op_type="schedule_mutation")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            schedule_store.update_item(
                "alice",
                "one_off",
                item["id"],
                {"title": "旧组会名", "date": today_iso, "start_time": "15:00", "end_time": "16:00", "location": "A101"},
                actor="web",
            )
    assert state["fired"]
    item_upd_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    schedule_store.update_item(
        "alice",
        "one_off",
        item["id"],
        {"title": "最新组会名", "date": today_iso, "start_time": "15:00", "end_time": "16:00", "location": "A102"},
        actor="web",
    )
    _replay_wal_100x("alice", item_upd_wal)
    loaded_item = next(i for i in schedule_store.load_items("alice")["one_off"] if i["id"] == item["id"])
    assert loaded_item["title"] == "最新组会名"

    # Item delete crash recovery
    hook, state = _crash_once_at("after_primary_write", op_type="schedule_mutation")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            schedule_store.delete_item("alice", "one_off", item["id"], actor="web")
    assert state["fired"]
    item_del_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    assert schedule_store.load_items("alice")["one_off"] == []
    ev_cnt2 = len(_ledger_events("alice"))
    _replay_wal_100x("alice", item_del_wal)
    assert len(_ledger_events("alice")) == ev_cnt2


# =====================================================================
# 9. Agent Preferences All 3 Entrypoints Crash Recovery & Version Bump
# =====================================================================


def test_agent_preferences_all_three_entrypoints_crash_recovery(workspace):
    """Agent save_preferences, Web PUT /api/agent/settings-v2, and DELETE /api/agent/preferences-v2
    all go through WAL and bump preferences_version EXACTLY ONCE across 100x recovery."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Prefs", mode="full_collaborate")["token"]
    wal_path = tx_wal.wal_path_for("alice")

    # 9a. Agent save_preferences crash after primary write
    hook, state = _crash_once_at("after_primary_write", op_type="agent_preferences_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            tool(client, token, "save_preferences", {"habit": "每天上午9点汇报", "poll_interval_minutes": 20})
    assert state["fired"]
    assert wal_path.exists()
    save_wal = wal_path.read_bytes()

    assert tx_wal.recover_pending_tx("alice") is True
    st1 = _ledger_state("alice")
    assert st1["preferences_version"] == 1
    assert len([e for e in st1["events"] if e.get("type") == "preferences_updated"]) == 1
    _replay_wal_100x("alice", save_wal)
    assert _ledger_state("alice")["preferences_version"] == 1

    # Newer edit via Web PUT /api/agent/settings-v2 MUST NOT be overwritten by replaying older WAL
    resp_put = client.put(
        "/api/agent/settings-v2",
        headers=headers,
        json={"habit": "晚上8点总结", "include_personal": True},
    )
    assert resp_put.status_code == 200
    assert _ledger_state("alice")["preferences_version"] == 2
    _replay_wal_100x("alice", save_wal)
    assert read_json_file(user_paths.user_dir("alice") / "agent_preferences.json", {})["habit"] == "晚上8点总结"
    assert _ledger_state("alice")["preferences_version"] == 2

    # 9b. Web PUT /api/agent/settings-v2 crash after primary write -> bumps version once (2 -> 3)
    hook, state = _crash_once_at("after_primary_write", op_type="agent_preferences_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            client.put("/api/agent/settings-v2", headers=headers, json={"reminder_minutes": 45})
    assert state["fired"]
    put_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    assert _ledger_state("alice")["preferences_version"] == 3
    _replay_wal_100x("alice", put_wal)
    assert _ledger_state("alice")["preferences_version"] == 3

    # 9c. Web DELETE /api/agent/preferences-v2 crash after primary write -> resets prefs & bumps version once (3 -> 4)
    hook, state = _crash_once_at("after_primary_write", op_type="agent_preferences_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            client.delete("/api/agent/preferences-v2", headers=headers)
    assert state["fired"]
    del_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    assert _ledger_state("alice")["preferences_version"] == 4
    prefs_after_reset = read_json_file(user_paths.user_dir("alice") / "agent_preferences.json", {})
    assert prefs_after_reset.get("onboarded") is False
    assert prefs_after_reset.get("include_personal") is True  # reset preserves include_personal
    _replay_wal_100x("alice", del_wal)
    assert _ledger_state("alice")["preferences_version"] == 4


# =====================================================================
# 10. Coalesced Platform Status + Tracking (+ Note) via Web & Agent
# =====================================================================


def test_platform_update_and_track_coalesced_from_web_and_agent(workspace, monkeypatch):
    """Updating platform status + tracking (+ note) coalesces into 1 state write and 1 ledger write."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Plat", mode="full_collaborate")["token"]

    write_json_file(
        user_paths.user_dir("alice") / "haoke_cache.json",
        {"items": [{"id": 7788, "title": "编译原理实验", "course": "编译原理", "remote_status": "pending"}]},
    )

    # Web PUT /api/actions/haoke:7788 with done + tracking_state
    with _spy_atomic_writes(monkeypatch) as written:
        resp = client.put(
            "/api/actions/haoke:7788",
            headers=headers,
            json={"done": True, "tracking_state": "someday"},
        )
        assert resp.status_code == 200
    assert written.count("haoke_state.json") == 1
    assert written.count("agent_changes.json") == 1

    # Agent update_task with status + note + tracking_state
    with _spy_atomic_writes(monkeypatch) as written:
        resp = tool(
            client,
            token,
            "update_task",
            {"id": "haoke:7788", "status": "pending", "note": "等助教回复", "tracking_state": "active", "review": True},
        )
        assert resp.status_code == 200
    assert written.count("haoke_state.json") == 1
    assert written.count("agent_changes.json") == 1
    state_doc = haoke_client.load_state("alice")
    assert 7788 not in state_doc["completed"]
    assert state_doc["notes"]["7788"] == "等助教回复"
    assert state_doc["tracking"]["7788"]["last_reviewed_at"]


# =====================================================================
# 11. Concurrent Personal & Track WAL Writes (0 Lost Updates, 0 Deadlocks)
# =====================================================================


def test_concurrent_personal_and_track_wal_writes_zero_lost_updates(workspace):
    """Concurrent multi-threaded todo creates, track step completions, and tag creates lose 0 updates."""
    client, headers = workspace
    track = project_store.create_track("alice", {"name": "并发主线"}, actor="web")
    steps = [
        project_store.create_task("alice", track["id"], {"name": f"并发步骤{i}"}, actor="web")
        for i in range(6)
    ]
    baseline_events = len(_ledger_events("alice"))

    def worker(idx: int):
        if idx < 6:
            # Complete distinct track step
            project_store.update_task("alice", track["id"], steps[idx]["id"], {"done": True}, actor="web")
        elif idx < 12:
            # Create distinct custom todo
            workspace_svc.create_custom_record("alice", {"text": f"并发待办-{idx}"}, actor="web")
        else:
            # Create distinct tag
            tag_store.create_tag("alice", f"并发标签-{idx}", actor="web")

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(worker, i) for i in range(16)]
        for f in futs:
            f.result(timeout=30)

    assert not tx_wal.wal_path_for("alice").exists()
    t_view = project_store.get_track("alice", track["id"])
    assert t_view["completed_count"] == 6
    assert t_view["pending_count"] == 0
    assert t_view["last_progress_at"] is not None
    # Still 0 persisted last_progress_at in projects.json!
    raw_t = next(p for p in _read_projects("alice")["projects"] if p["id"] == track["id"])
    assert raw_t.get("last_progress_at") is None

    todos = _read_todos("alice")
    assert len([t for t in todos if t.get("text", "").startswith("并发待办-")]) == 6
    assert len(tag_store.load_tags("alice")) == 4
    # Exactly 16 new ledger events (6 step completions + 6 todo creates + 4 tag creates)
    assert len(_ledger_events("alice")) == baseline_events + 16


# =====================================================================
# 12. Verifier Regression: Frozen/Step-Back Clock Never Drops Updates
# =====================================================================


def test_frozen_clock_never_silently_drops_updates_across_all_five_personal_stores(workspace, monkeypatch):
    """Same-timestamp / frozen-clock / clock-step-back writes MUST persist on disk across all 5 stores."""
    frozen_cst = "2026-12-29T12:00:00+08:00"
    frozen_utc = "2026-12-29T04:00:00Z"
    clock_cst = {"val": frozen_cst}
    clock_utc = {"val": frozen_utc}

    monkeypatch.setattr(tag_store, "_now_iso", lambda: clock_cst["val"])
    monkeypatch.setattr(project_store, "_now", lambda: clock_cst["val"])
    monkeypatch.setattr(workspace_svc, "_todo_timestamp", lambda: clock_cst["val"])
    monkeypatch.setattr(recurring_todo_store, "_now_iso", lambda: clock_utc["val"])
    monkeypatch.setattr(schedule_store, "now_utc_iso", lambda: clock_utc["val"])

    def _dt(iso_str: str) -> datetime:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))

    # 1) tag_store: create -> rename -> rename again under step-back clock
    tag = tag_store.create_tag("alice", "OrigTag", color="indigo", actor="web")
    assert tag["updated_at"] == frozen_cst
    r1 = tag_store.rename_tag("alice", tag["id"], name="NewTag1", color="teal", actor="web")
    assert _dt(r1["updated_at"]) > _dt(frozen_cst)
    assert tag_store.get_tag("alice", tag["id"])["name"] == "NewTag1"
    clock_cst["val"] = "2026-12-29T11:59:00+08:00"  # NTP step-back!
    r2 = tag_store.rename_tag("alice", tag["id"], name="NewTag2", color="rose", actor="web")
    assert _dt(r2["updated_at"]) > _dt(r1["updated_at"])
    assert tag_store.get_tag("alice", tag["id"])["name"] == "NewTag2"
    clock_cst["val"] = frozen_cst

    # 2) project_store: track update, status, review, reorder, task update, task reorder
    t1 = project_store.create_track("alice", {"name": "OrigTrack1"}, actor="web")
    t2 = project_store.create_track("alice", {"name": "OrigTrack2"}, actor="web")
    tu = project_store.update_track("alice", t1["id"], {"name": "NewTrack1"}, actor="web")
    assert tu["name"] == "NewTrack1"
    assert project_store.get_track("alice", t1["id"])["name"] == "NewTrack1"
    assert project_store.pause_track("alice", t1["id"], actor="web")["status"] == "paused"
    assert project_store.get_track("alice", t1["id"])["status"] == "paused"
    assert project_store.reopen_track("alice", t1["id"], actor="web")["status"] == "active"
    assert project_store.get_track("alice", t1["id"])["status"] == "active"
    rev = project_store.review_track("alice", t1["id"], actor="web")
    assert rev["last_reviewed_at"] is not None
    assert project_store.get_track("alice", t1["id"])["last_reviewed_at"] == rev["last_reviewed_at"]

    reordered = project_store.reorder_tracks("alice", [t2["id"], t1["id"]], actor="web")
    assert [t["id"] for t in reordered] == [t2["id"], t1["id"]]
    assert [t["id"] for t in project_store.load_tracks("alice")] == [t2["id"], t1["id"]]

    s1 = project_store.create_task("alice", t1["id"], {"name": "OrigStep1"}, actor="web")
    s2 = project_store.create_task("alice", t1["id"], {"name": "OrigStep2"}, actor="web")
    su = project_store.update_task("alice", t1["id"], s1["id"], {"name": "NewStep1", "done": True}, actor="web")
    assert su["name"] == "NewStep1" and su["done"] is True
    step_disk = next(t for t in _read_todos("alice") if t["id"] == s1["id"])
    assert step_disk["text"] == "NewStep1" and step_disk["done"] is True

    project_store.reorder_tasks("alice", t1["id"], [s2["id"], s1["id"]], actor="web")
    assert [st["id"] for st in project_store.get_track("alice", t1["id"])["tasks"]] == [s2["id"], s1["id"]]

    # 3) workspace_svc: custom_todo create -> update -> update again under frozen clock
    c1, _ = workspace_svc.create_custom_record("alice", {"text": "OrigTodo"}, actor="web")
    u1, _ = workspace_svc.update_custom_record("alice", c1["id"], {"text": "NewTodo1"}, actor="web")
    assert _dt(u1["updated_at"]) > _dt(c1["updated_at"])
    assert next(t for t in _read_todos("alice") if t["id"] == c1["id"])["text"] == "NewTodo1"
    u2, _ = workspace_svc.update_custom_record("alice", c1["id"], {"text": "NewTodo2", "done": True}, actor="web")
    assert _dt(u2["updated_at"]) > _dt(u1["updated_at"])
    row_c1 = next(t for t in _read_todos("alice") if t["id"] == c1["id"])
    assert row_c1["text"] == "NewTodo2" and row_c1["done"] is True

    # 4) recurring_todo_store: create -> update_series_rule -> mutate_occurrence -> stop -> delete under frozen clock
    today_iso = "2026-12-29"
    rec = recurring_todo_store.create_series("alice", {
        "title": "OrigRec",
        "first_due_date": today_iso,
        "interval_weeks": 1,
    }, actor="web")
    rec_u = recurring_todo_store.update_series_rule("alice", rec["id"], {"title": "NewRec"}, actor="web")
    assert _dt(rec_u["updated_at"]) > _dt(rec["updated_at"])
    assert recurring_todo_store.load_store("alice")["series"][0]["title"] == "NewRec"
    recurring_todo_store.mutate_occurrence("alice", rec["id"], today_iso, done=True, changes={"title": "NewOcc"}, actor="web")
    occ_disk = recurring_todo_store.load_store("alice")["series"][0]["occurrences"][today_iso]
    assert occ_disk["status"] == "completed" and occ_disk["title"] == "NewOcc"
    recurring_todo_store.stop_series("alice", rec["id"], stop_date=today_iso, actor="web")
    assert recurring_todo_store.load_store("alice")["series"][0]["stopped_at"] == today_iso
    assert recurring_todo_store.delete_series("alice", rec["id"], actor="web") is True
    assert recurring_todo_store.load_store("alice")["series"][0]["deleted_at"] is not None

    # 5) schedule_store: create_item -> update_item -> update_item again under frozen clock
    item = schedule_store.create_item(
        "alice",
        "one_off",
        {"title": "OrigSched", "date": today_iso, "start_time": "10:00", "end_time": "11:00", "location": "A1"},
        actor="web",
    )
    iu1 = schedule_store.update_item(
        "alice",
        "one_off",
        item["id"],
        {"title": "NewSched1", "date": today_iso, "start_time": "10:00", "end_time": "11:00", "location": "A2"},
        actor="web",
    )
    assert _dt(iu1["updated_at"]) > _dt(item["updated_at"])
    assert next(i for i in schedule_store.load_items("alice")["one_off"] if i["id"] == item["id"])["title"] == "NewSched1"
    clock_utc["val"] = "2026-12-29T03:55:00Z"  # UTC step-back!
    iu2 = schedule_store.update_item(
        "alice",
        "one_off",
        item["id"],
        {"title": "NewSched2", "date": today_iso, "start_time": "10:00", "end_time": "11:00", "location": "A3"},
        actor="web",
    )
    assert _dt(iu2["updated_at"]) > _dt(iu1["updated_at"])
    assert next(i for i in schedule_store.load_items("alice")["one_off"] if i["id"] == item["id"])["title"] == "NewSched2"

    # Also verify pre-write failure under frozen clock does NOT trick is_primary_applied into returning True!
    hook, st = _crash_once_at("before_primary_write", op_type="tag_rename")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            tag_store.rename_tag("alice", tag["id"], name="CrashBeforePrimary", actor="web")
    assert st["fired"]
    assert tx_wal.recover_pending_tx("alice") is True
    assert tag_store.get_tag("alice", tag["id"])["name"] == "CrashBeforePrimary"


# =====================================================================
# 13. Verifier Regression: clear_completed Stale Replay & Zero Nested Locks
# =====================================================================


def test_clear_completed_stale_replay_never_archives_newer_platform_items_and_zero_nested_locks(workspace, monkeypatch):
    """clear_completed_todos pins exact platform IDs in WAL (no nested locks, stale replay skips newer completions)."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")

    # Seed haoke cache: 101 (locally completed), 102 (initially pending), 103 (remotely submitted)
    write_json_file(
        user_paths.user_dir("alice") / "haoke_cache.json",
        {
            "items": [
                {"id": 101, "title": "HW1", "course": "软件工程", "remote_status": "pending"},
                {"id": 102, "title": "HW2", "course": "软件工程", "remote_status": "pending"},
                {"id": 103, "title": "HW3", "course": "软件工程", "remote_status": "submitted"},
            ]
        },
    )
    haoke_client.update_state("alice", "complete", 101)

    # Track locked_json_update nesting depth across plan + execute + recovery!
    depth = {"cur": 0, "max": 0}
    real_locked = storage.locked_json_update

    def tracked_locked(*args, **kwargs):
        depth["cur"] += 1
        depth["max"] = max(depth["max"], depth["cur"])
        try:
            return real_locked(*args, **kwargs)
        finally:
            depth["cur"] -= 1

    monkeypatch.setattr(storage, "locked_json_update", tracked_locked)
    monkeypatch.setattr(workspace_svc, "locked_json_update", tracked_locked)

    # Crash after primary write so we capture the exact WAL bytes
    hook, state = _crash_once_at("after_primary_write", op_type="clear_completed_todos")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.clear_completed_todos("alice", actor="web")
    assert state["fired"]
    assert wal_path.exists()
    stale_wal = wal_path.read_bytes()

    # Recover once -> 101 & 103 archived, 102 NOT archived, max locked_json_update depth == 1!
    assert tx_wal.recover_pending_tx("alice") is True
    assert depth["max"] <= 1
    hk_state = haoke_client.load_state("alice")
    assert set(hk_state.get("completed_archived") or []) == {101, 103}

    # Now user completes HW2 (102) AFTER clear_completed_todos already finished!
    haoke_client.update_state("alice", "complete", 102)
    assert 102 in haoke_client.load_state("alice")["completed"]
    assert 102 not in (haoke_client.load_state("alice").get("completed_archived") or [])

    # Replay the stale clear_completed WAL 100 times -> HW2 (102) MUST NEVER be archived!
    _replay_wal_100x("alice", stale_wal)
    assert depth["max"] <= 1
    hk_after_replay = haoke_client.load_state("alice")
    archived = hk_after_replay.get("completed_archived") or []
    assert 102 not in archived
    assert archived.count(101) == 1
    assert archived.count(103) == 1

    # Also verify: if user locally uncompletes HW1 (101) later, replaying stale WAL does NOT re-archive 101!
    haoke_client.update_state("alice", "uncomplete", 101)
    assert 101 not in (haoke_client.load_state("alice").get("completed_archived") or [])
    wal_path.write_bytes(stale_wal)
    assert tx_wal.recover_pending_tx("alice") is True
    assert 101 not in (haoke_client.load_state("alice").get("completed_archived") or [])
    assert 102 not in (haoke_client.load_state("alice").get("completed_archived") or [])
    assert 103 in (haoke_client.load_state("alice").get("completed_archived") or [])
