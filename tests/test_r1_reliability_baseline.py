"""Stage R1 fault-injection reliability baseline tests.

Covers:
1. Zero silent Agent ledger loss across business & Agent/MCP mutations when
   `agent_ledger` writes fail or ledger files are corrupt/wrong-shape.
2. Immediate non-fresh / degraded reporting on the VERY FIRST partial sync
   failure immediately after a fresh complete sync (Haoke + representative platforms).
"""
from contextlib import nullcontext
import json
from unittest.mock import Mock

import pytest

import agent_ledger
import haoke_client
import http_sync
import platform_http
import platform_sync
import project_store
import recurring_todo_store
import schedule_store
import tag_store
import tongji_oj_client
import user_paths
import zhihuishu_browser
import zhihuishu_store
import zhihuishu_worker
import zhixuemeng_client
from storage import JsonFileCorruptionError, read_json_file, write_json_file
from test_action_workspace import workspace
from test_agent_v2 import bearer, issue, tool


def _mock_response(payload, status=200):
    response = Mock(status_code=status)
    response.json.return_value = payload
    return response


def _seed_initial_cursor(client, headers, mode="full_collaborate"):
    issued = issue(client, headers, name=f"PA-{mode}", mode=mode)
    token = issued["token"]
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    return token, cursor


# =====================================================================
# Part 1: Fault injection of agent_ledger write failure (zero silent loss)
# =====================================================================


@pytest.mark.parametrize("inject_target", ["locked_json_update", "record_entity_event"])
def test_track_step_completion_ledger_failure_never_silently_drops(workspace, monkeypatch, inject_target):
    """Completing a long-term track step when agent_ledger write fails must NOT return 200 + 0 events + no resync."""
    client, headers = workspace
    token, _ = _seed_initial_cursor(client, headers)

    track = client.post("/api/tracks", headers=headers, json={"name": "毕业设计"}).get_json()["track"]
    step = client.post(
        f"/api/projects/{track['id']}/tasks",
        headers=headers,
        json={"name": "完成开题报告"},
    ).get_json()["task"]

    # Capture a post-creation cursor and an active second PA cursor.
    token_b = issue(client, headers, name="PA-Second", mode="full_collaborate")["token"]
    cursor_a = tool(client, token, "get_overview").get_json()["cursor"]
    cursor_b = tool(client, token_b, "get_overview").get_json()["cursor"]

    def boom(*args, **kwargs):
        raise OSError("simulated disk full on agent_changes.json")

    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, inject_target, boom)
        resp = client.put(
            f"/api/projects/{track['id']}/tasks/{step['id']}",
            headers=headers,
            json={"done": True},
        )
        assert resp.status_code == 503
        body = resp.get_json()
        assert body["ok"] is False
        assert body["code"] == "ledger_write_failed"

        # Even while the fault is still active, incremental polling must demand resync.
        still_failing_poll = tool(client, token, "list_changes", {"cursor": cursor_a}).get_json()
        assert still_failing_poll.get("resync_required") is True

    # Once the transient fault clears, BOTH PAs holding pre-fault cursors must get resync_required=True.
    poll_a = tool(client, token, "list_changes", {"cursor": cursor_a}).get_json()
    assert poll_a.get("resync_required") is True

    # PA-A resyncs via get_overview -> observes the completed step & obtains a fresh cursor.
    overview_a = tool(client, token, "get_overview").get_json()
    tr_summary = next(t for t in overview_a["tracks_summary"] if t["id"] == track["id"])
    assert tr_summary["completed_count"] == 1
    fresh_cursor_a = overview_a["cursor"]
    assert fresh_cursor_a != cursor_a

    # Subsequent poll with the fresh cursor is clean (no spurious resync loop).
    clean_poll = tool(client, token, "list_changes", {"cursor": fresh_cursor_a}).get_json()
    assert not clean_poll.get("resync_required")
    assert clean_poll["has_changes"] is False

    # Even after a later mutation succeeds, PA-B with the old pre-fault cursor must STILL resync.
    assert client.post("/api/custom/todos", headers=headers, json={"text": "后续正常待办"}).status_code == 200
    poll_b = tool(client, token_b, "list_changes", {"cursor": cursor_b}).get_json()
    assert poll_b.get("resync_required") is True


def test_brand_new_account_initial_zero_cursor_forces_resync_after_ledger_failure(workspace, monkeypatch):
    """Even when a brand-new account starts at cursor 'initial:0', a ledger write failure forces resync."""
    client, headers = workspace
    token, initial_cursor = _seed_initial_cursor(client, headers)
    assert initial_cursor == "initial:0"

    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", Mock(side_effect=OSError("disk error")))
        resp = client.post("/api/custom/todos", headers=headers, json={"text": "首条待办"})
        assert resp.status_code == 503

    poll = tool(client, token, "list_changes", {"cursor": initial_cursor}).get_json()
    assert poll.get("resync_required") is True

    # Resync via get_overview picks up the persisted todo and stabilizes cursor.
    overview = tool(client, token, "get_overview").get_json()
    assert any(t["title"] == "首条待办" for t in overview["tasks"])
    next_poll = tool(client, token, "list_changes", {"cursor": overview["cursor"]}).get_json()
    assert not next_poll.get("resync_required")


def test_resync_marker_persists_across_in_memory_reset(workspace, monkeypatch):
    """Disk-persisted resync marker still forces resync if process memory is cleared."""
    client, headers = workspace
    token, _ = _seed_initial_cursor(client, headers)
    todo = client.post("/api/custom/todos", headers=headers, json={"text": "待办1"}).get_json()["todo"]
    cursor = tool(client, token, "get_overview").get_json()["cursor"]

    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", Mock(side_effect=OSError("ledger write failed")))
        resp = client.put(f"/api/custom/todos/{todo['id']}", headers=headers, json={"done": True})
        assert resp.status_code == 503

    # Simulate a process restart by clearing in-memory pending resync state.
    agent_ledger._pending_resync_tokens.clear()

    poll = tool(client, token, "list_changes", {"cursor": cursor}).get_json()
    assert poll.get("resync_required") is True


def test_regular_todo_and_workspace_action_and_other_store_mutations_never_swallow_ledger_error(workspace, monkeypatch):
    """Regular custom todos, /api/actions, tags, schedules, and recurring todos all fail loudly + mark resync."""
    client, headers = workspace
    token, _ = _seed_initial_cursor(client, headers)

    todo = client.post("/api/custom/todos", headers=headers, json={"text": "常规待办"}).get_json()["todo"]
    tag = client.post("/api/tags", headers=headers, json={"name": "科研"}).get_json()["tag"]
    sched = client.post(
        "/api/schedule/one-off",
        headers=headers,
        json={"title": "组会", "date": "2026-07-10", "start_time": "14:00", "end_time": "15:00"},
    ).get_json()["item"]
    rec = client.post(
        "/api/recurring-todos",
        headers=headers,
        json={"title": "周报", "first_due_date": "2026-07-10", "interval_weeks": 1},
    ).get_json()["series"]

    cases = [
        ("PUT", f"/api/custom/todos/{todo['id']}", {"text": "改名待办"}),
        ("PUT", f"/api/actions/{todo['ref']}", {"done": True}),
        ("DELETE", f"/api/custom/todos/{todo['id']}", None),
        ("PUT", f"/api/tags/{tag['id']}", {"name": "学术"}),
        ("PUT", f"/api/schedule/one-off/{sched['id']}", {"title": "组会改期", "date": "2026-07-10", "start_time": "15:00", "end_time": "16:00"}),
        ("PUT", f"/api/recurring-todos/{rec['id']}/occurrences/2026-07-10/complete", {"done": True}),
    ]

    for method, url, payload in cases:
        cursor = tool(client, token, "get_overview").get_json()["cursor"]
        with monkeypatch.context() as mp:
            mp.setattr(agent_ledger, "locked_json_update", Mock(side_effect=OSError("disk full")))
            resp = client.open(url, method=method, headers=headers, json=payload)
            assert resp.status_code == 503, f"{method} {url} silently returned {resp.status_code}"
            assert resp.get_json()["code"] == "ledger_write_failed"

        poll = tool(client, token, "list_changes", {"cursor": cursor}).get_json()
        assert poll.get("resync_required") is True, f"{method} {url} did not force resync"


def test_platform_assignment_completion_tracking_override_and_sync_never_swallow_ledger_error(workspace, monkeypatch):
    """Platform state updates (complete/tracking/override) and platform_sync ledger failures force resync."""
    client, headers = workspace
    token, _ = _seed_initial_cursor(client, headers)

    write_json_file(
        user_paths.user_dir("alice") / "haoke_cache.json",
        [{"id": 101, "title": "高数作业1", "course": "高等数学", "due_ts": "2026-07-15T23:59:00+08:00", "remote_status": "pending"}],
    )
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)

    # 1. Platform completion via /api/haoke/state when record_local_state fails
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "record_local_state", Mock(side_effect=OSError("ledger failure")))
        resp = client.post("/api/haoke/state", headers=headers, json={"action": "complete", "id": 101})
        assert resp.status_code == 503
        assert resp.get_json()["code"] == "ledger_write_failed"
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True

    # 2. Platform tracking update via /api/actions/haoke:101 when record_entity_event fails
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "record_entity_event", Mock(side_effect=OSError("ledger failure")))
        resp = client.put("/api/actions/haoke:101", headers=headers, json={"tracking_state": "someday"})
        assert resp.status_code == 503
        assert resp.get_json()["code"] == "ledger_write_failed"
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True

    # 3. Platform override via /api/platform/haoke/override when record_entity_event fails
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "record_entity_event", Mock(side_effect=OSError("ledger failure")))
        resp = client.post("/api/platform/haoke/override", headers=headers, json={"id": 101, "title": "高数作业1-改名"})
        assert resp.status_code == 503
        assert resp.get_json()["code"] == "ledger_write_failed"
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True

    # 4. platform_sync.record_result when agent_ledger.record fails
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "record", Mock(side_effect=OSError("sync ledger failure")))
        with pytest.raises(agent_ledger.LedgerWriteError):
            platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True


def test_agent_http_and_mcp_mutations_never_swallow_ledger_error(workspace, monkeypatch):
    """Agent HTTP tool endpoints and MCP tools/call surface ledger failure and force resync."""
    client, headers = workspace
    token, _ = _seed_initial_cursor(client, headers, mode="full_collaborate")

    write_json_file(
        user_paths.user_dir("alice") / "canvas_cache.json",
        [{"id": "canvas:assignment:55", "title": "实验二", "course": "数据结构", "due_ts": "2026-07-20T23:59:00+08:00"}],
    )
    created = tool(client, token, "create_task", {"title": "Agent 待办"}).get_json()

    # 1. Agent HTTP update_task under ledger write failure
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", Mock(side_effect=OSError("disk full")))
        resp = tool(client, token, "update_task", {"id": created["id"], "status": "completed"})
        assert resp.status_code == 503
        assert resp.get_json()["code"] == "ledger_write_failed"
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True

    # 2. Agent HTTP update_assignment under record_local_state failure
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "record_local_state", Mock(side_effect=OSError("disk full")))
        resp = tool(client, token, "update_assignment", {"id": "canvas:assignment:55", "status": "completed"})
        assert resp.status_code == 503
        assert resp.get_json()["code"] == "ledger_write_failed"
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True

    # 3. Agent HTTP manage_track, save_preferences under ledger write failure
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "record_entity_event", Mock(side_effect=OSError("disk full")))
        resp = tool(client, token, "manage_track", {"action": "create", "name": "竞赛主线"})
        assert resp.status_code == 503
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True

    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "record_preferences_updated", Mock(side_effect=OSError("disk full")))
        resp = tool(client, token, "save_preferences", {"habit": "早上复习"})
        assert resp.status_code == 503
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True

    # 4. MCP JSON-RPC tools/call under ledger write failure
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", Mock(side_effect=OSError("disk full")))
        mcp_resp = client.post(
            "/mcp",
            headers=bearer(token),
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "create_task", "arguments": {"title": "MCP 待办"}},
            },
        )
        assert mcp_resp.status_code == 503
        rpc = mcp_resp.get_json()
        assert "error" in rpc and rpc["error"]["data"]["code"] == "ledger_write_failed"
    assert tool(client, token, "list_changes", {"cursor": cursor}).get_json().get("resync_required") is True


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"{not valid json",
        b"[]",
        b'"corrupt-string"',
        b'{"events": "not-a-list"}',
        b'{"sequence": "not-an-int", "events": []}',
    ],
)
def test_corrupt_or_wrong_shape_ledger_fails_closed_without_overwriting(workspace, raw_bytes):
    """A malformed or wrong-shape agent_changes.json must fail closed (503) and NEVER be overwritten."""
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="full_collaborate")["token"]
    ledger_path = user_paths.user_dir("alice") / "agent_changes.json"
    ledger_path.write_bytes(raw_bytes)

    # Mutation fails closed with 503 and preserves exact bytes on disk.
    resp = client.post("/api/custom/todos", headers=headers, json={"text": "不应覆盖损坏账本"})
    assert resp.status_code == 503
    assert ledger_path.read_bytes() == raw_bytes

    # Agent incremental polling and overview also fail closed (never pretend has_changes=False).
    assert tool(client, token, "list_changes", {"cursor": "initial:0"}).status_code == 503
    assert tool(client, token, "get_overview").status_code == 503
    mcp_res = client.post(
        "/mcp",
        headers=bearer(token),
        json={"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "canvas://overview"}},
    )
    assert mcp_res.status_code == 503
    assert ledger_path.read_bytes() == raw_bytes


def test_wrong_shape_snapshots_file_fails_closed_without_overwriting(workspace):
    """A wrong-shape agent_snapshots.json must raise JsonFileCorruptionError and never be overwritten."""
    snap_path = user_paths.user_dir("alice") / "agent_snapshots.json"
    raw = b'["wrong-shape"]'
    snap_path.write_bytes(raw)
    write_json_file(
        user_paths.user_dir("alice") / "haoke_cache.json",
        [{"id": 1, "title": "作业1", "course": "数学", "due_ts": None}],
    )
    with pytest.raises(JsonFileCorruptionError):
        platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    assert snap_path.read_bytes() == raw


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"{corrupt",
        b"[]",
        b"{}",
        b'{"epoch": ""}',
        b'{"epoch": 123}',
    ],
)
def test_corrupt_or_wrong_shape_resync_marker_fails_closed_without_deleting_or_looping(workspace, raw_bytes):
    """Corrupt or wrong-shape agent_ledger_resync.json must fail closed (503) without deleting/overwriting."""
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="full_collaborate")["token"]
    marker_path = user_paths.user_dir("alice") / "agent_ledger_resync.json"
    marker_path.write_bytes(raw_bytes)

    # Mutations, get_overview, list_changes, and MCP tools/call all fail closed with 503.
    assert client.post("/api/custom/todos", headers=headers, json={"text": "待办"}).status_code == 503
    assert tool(client, token, "get_overview").status_code == 503
    assert tool(client, token, "list_changes", {"cursor": "initial:0"}).status_code == 503
    mcp_resp = client.post(
        "/mcp",
        headers=bearer(token),
        json={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "create_task", "arguments": {"title": "MCP损坏测试"}},
        },
    )
    assert mcp_resp.status_code == 503
    assert mcp_resp.get_json()["error"]["data"]["code"] == "ledger_corrupt"

    # Marker file was NEVER deleted or overwritten.
    assert marker_path.exists()
    assert marker_path.read_bytes() == raw_bytes


def test_ledger_write_failure_marks_resync_exactly_once_and_no_stale_flush_revert(workspace, monkeypatch):
    """Verify (1) single mark_resync_required per failure and (2) concurrent changes() does not revert epoch."""
    client, headers = workspace
    token, _ = _seed_initial_cursor(client, headers)

    mark_calls = []
    real_mark = agent_ledger.mark_resync_required

    def spy_mark(username, *, reason="ledger_write_failed"):
        marker = real_mark(username, reason=reason)
        mark_calls.append(marker["epoch"])
        return marker

    monkeypatch.setattr(agent_ledger, "mark_resync_required", spy_mark)
    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", Mock(side_effect=OSError("disk full")))
        resp = client.post("/api/custom/todos", headers=headers, json={"text": "单次标记测试"})
        assert resp.status_code == 503
    assert len(mark_calls) == 1

    # Simulate TOCTOU race: changes() reads pending E1, then before locked_json_update acquires
    # the lock another caller already flushed E1 and appended a new event on E1 (or rotated to E2).
    e1 = mark_calls[0]
    real_locked = agent_ledger.locked_json_update
    raced = {"done": False}

    def racing_locked_update(path, default, fn):
        if path == agent_ledger._path("alice") and not raced["done"]:
            raced["done"] = True
            # Concurrent writer flushes E1, clears marker, and writes a fresh event under E1,
            # then another fault sets E2 and flushes E2 + writes a new event.
            real_locked(path, default, fn)
            agent_ledger._clear_pending_resync("alice", e1)
            e2_marker = real_mark("alice", reason="later_fault")
            agent_ledger.record_entity_event("alice", "custom_todo", "created", 999, {"title": "E2事件"})
            # Verify state is now on E2 with event seq present.
            after_e2 = read_json_file(path, {})
            assert after_e2["epoch"] == e2_marker["epoch"]
            assert len(after_e2["events"]) == 1
        return real_locked(path, default, fn)

    monkeypatch.setattr(agent_ledger, "locked_json_update", racing_locked_update)
    result = agent_ledger.changes("alice")
    final_state = read_json_file(agent_ledger._path("alice"), {})
    assert final_state["epoch"] != e1
    assert len(final_state["events"]) == 1
    assert result["cursor"].startswith(f"{final_state['epoch']}:")


# =====================================================================
# Part 2: Partial sync failure after fresh complete sync
# =====================================================================


def test_haoke_partial_sync_after_fresh_success_immediately_degrades_agent_and_preserves_cache(workspace, monkeypatch):
    """Haoke succeeds once (fresh), then immediately hits a partial failure (1 course fails, 1 succeeds).
    Agent must NOT report `fresh`, must list `haoke` in `degraded_sources`, must preserve `last_success_at`
    and cached items for the failed course, and must recover once a complete sync succeeds.
    """
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="read")["token"]
    folder = user_paths.user_dir("alice")
    cache_path = folder / "haoke_cache.json"

    monkeypatch.setattr(haoke_client, "has_credentials", lambda username: True)
    monkeypatch.setattr(haoke_client, "_get_token", lambda username: "test-token")
    monkeypatch.setattr(
        haoke_client,
        "_fetch_my_courses",
        lambda *args, **kw: [
            {"classId": "c_math", "className": "高等数学"},
            {"classId": "c_cs", "className": "数据结构"},
        ],
    )

    # Round 1: Complete successful sync across both courses.
    session = Mock()

    def round1_post(url, json, timeout):
        if not url.endswith("/listTask"):
            return _mock_response({"code": 200, "data": {"rowList": []}})
        if json["classId"] == "c_math":
            return _mock_response({"code": 200, "data": {"rowList": [{"taskId": 10, "taskName": "高数习题1"}]}})
        return _mock_response({"code": 200, "data": {"rowList": [{"taskId": 20, "taskName": "链表实验"}]}})

    session.post.side_effect = round1_post
    monkeypatch.setattr(haoke_client.requests, "Session", lambda: nullcontext(session))

    res1 = haoke_client._run_background_refresh("alice")
    assert res1["ok"] is True and res1.get("sync_complete") is not False
    st1 = platform_sync.get("alice", "haoke")
    assert st1["connection_state"] == "connected"
    assert st1["data_state"] == "fresh"
    assert st1["consecutive_failures"] == 0
    prior_success_at = st1["last_success_at"]
    assert prior_success_at is not None

    ov1 = tool(client, token, "get_overview").get_json()
    assert ov1["platforms"]["haoke"]["freshness"] == "fresh"
    assert ov1["platforms"]["haoke"]["data_state"] == "fresh"
    assert "haoke" not in ov1["degraded_sources"]
    cursor1 = ov1["cursor"]

    # Round 2: IMMEDIATELY hit a partial sync failure (高等数学 fails, 数据结构 succeeds with a new task).
    def round2_post(url, json, timeout):
        if json["classId"] == "c_math":
            return _mock_response({"code": 500, "message": "upstream timeout"}, status=503)
        if url.endswith("/listTask"):
            return _mock_response({
                "code": 200,
                "data": {"rowList": [
                    {"taskId": 20, "taskName": "链表实验"},
                    {"taskId": 21, "taskName": "二叉树实验"},
                ]},
            })
        return _mock_response({"code": 200, "data": {"rowList": []}})

    session.post.side_effect = round2_post
    res2 = haoke_client._run_background_refresh("alice")
    assert res2["sync_complete"] is False and res2["partial"] is True
    assert res2["failed_courses"] == ["高等数学"]

    # Cached item for failed course is preserved AND new item for succeeded course is saved.
    cached_items = {item["id"]: item for item in read_json_file(cache_path, [])}
    assert set(cached_items.keys()) == {10, 20, 21}
    assert cached_items[10]["title"] == "高数习题1"
    assert cached_items[21]["title"] == "二叉树实验"

    # Platform sync status records partial failure without advancing last_success_at.
    st2 = platform_sync.get("alice", "haoke")
    assert st2["connection_state"] == "connected"
    assert st2["data_state"] == "partial"
    assert st2["last_success_at"] == prior_success_at
    assert st2["consecutive_failures"] == 1
    assert st2["error_code"] == "sync_incomplete"
    assert st2["error_message"] and "高等数学" in st2["error_message"]
    assert st2["failed_courses"] == ["高等数学"]

    # Agent get_overview MUST NOT return `fresh` and MUST list `haoke` in `degraded_sources`.
    ov2 = tool(client, token, "get_overview").get_json()
    haoke_health = ov2["platforms"]["haoke"]
    assert haoke_health["freshness"] != "fresh"
    assert haoke_health["freshness"] == "partial"
    assert haoke_health["data_state"] == "partial"
    assert haoke_health["consecutive_failures"] == 1
    assert haoke_health["error_code"] == "sync_incomplete"
    assert haoke_health["failed_courses"] == ["高等数学"]
    assert "haoke" in ov2["degraded_sources"]

    # Agent list_changes reports degraded_sources AND platform_offline(state="partial").
    delta2 = tool(client, token, "list_changes", {"cursor": cursor1}).get_json()
    assert "haoke" in delta2["degraded_sources"]
    assert any(
        ev["type"] == "platform_offline" and ev["source"] == "haoke" and ev.get("state") == "partial"
        for ev in delta2["events"]
    )
    cursor2 = delta2["cursor"]

    # MCP canvas://health resource agrees.
    health_res = client.post(
        "/mcp",
        headers=bearer(token),
        json={"jsonrpc": "2.0", "id": 11, "method": "resources/read", "params": {"uri": "canvas://health"}},
    ).get_json()["result"]
    health_json = json.loads(health_res["contents"][0]["text"])
    assert health_json["platforms"]["haoke"]["freshness"] == "partial"
    assert "haoke" in health_json["degraded_sources"]

    # Web bootstrap & Haoke cache-only endpoint also expose partial data_state & failed_courses.
    boot = client.get("/api/bootstrap").get_json()
    assert boot["platforms"]["haoke"]["sync"]["data_state"] == "partial"
    assert boot["platforms"]["haoke"]["sync"]["error_code"] == "sync_incomplete"
    assert boot["platforms"]["haoke"]["sync"]["failed_courses"] == ["高等数学"]

    # Round 3: Complete recovery restores fresh state and clears degraded_sources.
    session.post.side_effect = round1_post
    res3 = haoke_client._run_background_refresh("alice")
    assert res3["ok"] is True and res3.get("sync_complete") is not False
    ov3 = tool(client, token, "get_overview").get_json()
    assert ov3["platforms"]["haoke"]["freshness"] == "fresh"
    assert ov3["platforms"]["haoke"]["data_state"] == "fresh"
    assert ov3["platforms"]["haoke"]["failed_courses"] == []
    assert "haoke" not in ov3["degraded_sources"]

    delta3 = tool(client, token, "list_changes", {"cursor": cursor2}).get_json()
    assert any(ev["type"] == "platform_recovered" and ev["source"] == "haoke" for ev in delta3["events"])


def test_zhixuemeng_and_zhihuishu_and_tongjioj_partial_sync_immediately_degrade_agent(workspace, monkeypatch):
    """Representative platforms (Zhixuemeng, Zhihuishu, Tongji OJ) never report `fresh` on first partial failure."""
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="read")["token"]
    folder = user_paths.user_dir("alice")

    # --- 1. Zhixuemeng via platform_http.start_refresh ---
    zxm_cache = folder / "zhixuemeng_cache.json"
    old_zxm = {"id": "zxm_c2_old", "title": "旧课程作业", "url": "https://zxm.test?courseCode=c2"}
    write_json_file(zxm_cache, {"_user": "student", "items": [old_zxm], "sync_complete": True})
    platform_sync.record_result("alice", "zhixuemeng", ok=True, has_cache=True)
    zxm_prior = platform_sync.get("alice", "zhixuemeng")["last_success_at"]

    monkeypatch.setattr(zhixuemeng_client, "has_token", lambda u: True)
    monkeypatch.setattr(zhixuemeng_client, "_get_token", lambda u: "tok")
    monkeypatch.setattr(zhixuemeng_client, "_get_zxm_username", lambda u: "student")
    monkeypatch.setattr(
        zhixuemeng_client,
        "_http_get",
        lambda *a, **kw: _mock_response({
            "success": True,
            "result": {"records": [{"courseCode": "c1"}, {"courseCode": "c2"}]},
        }),
    )
    monkeypatch.setattr(
        zhixuemeng_client,
        "_scan_course",
        lambda tok, code, session=None: [{"id": "zxm_c1_new", "title": "新作业", "url": "https://zxm.test?courseCode=c1"}] if code == "c1" else None,
    )
    monkeypatch.setattr(http_sync, "submit_http_sync", lambda u, p, fn, **kw: (fn(), True)[1])

    assert platform_http.start_refresh("alice", "zhixuemeng") is True
    zxm_status = platform_sync.get("alice", "zhixuemeng")
    assert zxm_status["last_success_at"] == zxm_prior
    assert zxm_status["data_state"] == "partial"
    assert zxm_status["consecutive_failures"] == 1
    assert zxm_status["failed_courses"] == ["c2"]
    zxm_saved_ids = {i["id"] for i in read_json_file(zxm_cache, {})["items"]}
    assert zxm_saved_ids == {"zxm_c1_new", "zxm_c2_old"}

    # --- 2. Zhihuishu via zhihuishu_worker ---
    zhihuishu_store.save_cache("alice", [
        {"id": "zhs_1", "course": "大学物理", "title": "物理旧作业"},
        {"id": "zhs_2", "course": "线性代数", "title": "线代旧作业"},
    ], fetched_at=1000.0)
    zhihuishu_store.save_status("alice", {"session": "active", "last_fetch_at": 1000.0})
    platform_sync.record_result("alice", "zhihuishu", ok=True, has_cache=True)
    zhs_prior = platform_sync.get("alice", "zhihuishu")["last_success_at"]

    class PartialZhsBrowser:
        @staticmethod
        def run_user_cycle(username, should_fetch=True, force_fetch=False, now=None):
            return {
                "session_ok": True,
                "fetch_result": zhihuishu_browser.AssignmentFetchResult(
                    [{"id": "zhs_3", "course": "线性代数", "title": "线代新作业"}],
                    ok=True,
                    partial=True,
                    succeeded_courses=["线性代数"],
                    failed_courses=["大学物理"],
                ),
            }

    monkeypatch.setattr(zhihuishu_worker, "zhihuishu_browser", PartialZhsBrowser, raising=False)
    monkeypatch.setattr(zhihuishu_worker, "_fetch_with_browser", lambda b, u, o, sf, ff, now: (True, b.run_user_cycle(u)["fetch_result"]))
    assert zhihuishu_worker.run_scheduled_cycle("alice", now=5000.0, force_fetch=True) is False
    zhs_status = platform_sync.get("alice", "zhihuishu")
    assert zhs_status["last_success_at"] == zhs_prior
    assert zhs_status["data_state"] == "partial"
    assert zhs_status["error_code"] == "partial_fetch"
    assert zhs_status["failed_courses"] == ["大学物理"]
    zhs_saved_ids = {i["id"] for i in zhihuishu_store.load_cache("alice")["items"]}
    assert {"zhs_1", "zhs_3"} <= zhs_saved_ids

    # --- 3. Tongji OJ partial course failure ---
    tjoj_cache = folder / "tongjioj_cache.json"
    write_json_file(tjoj_cache, {
        "items": [{"id": "tjoj_old", "title": "旧OJ作业", "course_id": "45"}],
        "courses": [{"id": "45", "name": "算法"}],
    })
    platform_sync.record_result("alice", "tongjioj", ok=True, has_cache=True)
    tjoj_prior = platform_sync.get("alice", "tongjioj")["last_success_at"]

    monkeypatch.setattr(tongji_oj_client, "has_credentials", lambda u: True)
    monkeypatch.setattr(
        tongji_oj_client,
        "_fetch_authenticated_assignments",
        lambda u: (
            """
            <h2 data-id="45"><a>45: 算法</a></h2><div id="course45">加载失败</div>
            <h2 data-id="46"><a>46: 编译</a></h2><div id="course46"><table>
              <tr><td>词法分析</td><td>Default</td>
              <td><a href="/index.php/assignments/problems_list/601">2 problems</a></td>
              <td>0 submissions</td><td>0%</td><td></td><td>2099-12-01 10:30:00</td><td>Open</td></tr>
            </table></div>
            """,
            None,
        ),
    )
    job = object()
    tongji_oj_client._refresh_jobs["alice"] = job
    tongji_oj_client._run_background_refresh("alice", job)
    tjoj_status = platform_sync.get("alice", "tongjioj")
    assert tjoj_status["last_success_at"] == tjoj_prior
    assert tjoj_status["data_state"] == "partial"
    assert tjoj_status["error_code"] == "sync_incomplete"
    assert tjoj_status["failed_courses"] == ["算法"]
    assert tjoj_status["unconfirmed_scopes"][0]["id"] == "45"
    tjoj_saved_ids = {i["id"] for i in read_json_file(tjoj_cache, {})["items"]}
    assert {"tjoj_old", "tjoj_601"} <= tjoj_saved_ids

    # Agent get_overview marks ALL THREE as NOT fresh and includes ALL THREE in degraded_sources.
    ov = tool(client, token, "get_overview").get_json()
    for src in ("zhixuemeng", "zhihuishu", "tongjioj"):
        assert ov["platforms"][src]["freshness"] == "partial", f"{src} misreported as {ov['platforms'][src]['freshness']}"
        assert ov["platforms"][src]["data_state"] == "partial"
        assert src in ov["degraded_sources"], f"{src} missing from degraded_sources"
