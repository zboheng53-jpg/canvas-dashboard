"""Tests for Phase 2A unified task state machine, ledger snapshot decoupling, and time semantics."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import agent_auth
import agent_ledger
import canvas_auth
import platform_sync
import project_store
import user_paths
from platform_state import PlatformStateStore, build_platform_todos_response
from storage import read_json_file, write_json_file
from test_action_workspace import workspace  # noqa: F401
from task_state import (
    SHANGHAI_TZ,
    days_overdue,
    format_due_display,
    is_overdue,
    normalize_remote_status,
    parse_due_shanghai,
    resolve_task_state,
)


def _issue_full_token(client, headers, name="P2A"):
    resp = client.post(
        "/api/agent/token-v2",
        json={"name": name, "mode": "full_collaborate"},
        headers=headers,
    )
    assert resp.status_code == 201
    return resp.get_json()["token"]


def _tool(client, token, name, args=None):
    return client.post(
        f"/api/agent/v2/tools/{name}",
        json=args or {},
        headers={"Authorization": f"Bearer {token}"},
    )


# --- 1. task_state.py unit tests ---

def test_resolve_task_state_orthogonal_dimensions():
    # Upstream submitted + local none -> completed, no warning
    r1 = resolve_task_state(
        is_platform=True,
        remote_status="submitted",
        local_completion="none",
        ignored=False,
    )
    assert (r1.status, r1.is_done, r1.unsubmitted_warning) == ("completed", True, False)

    # Upstream submitted + local reopened -> pending (local overrides upstream!)
    r2 = resolve_task_state(
        is_platform=True,
        remote_status="submitted",
        local_completion="reopened",
        ignored=False,
    )
    assert (r2.status, r2.is_done, r2.unsubmitted_warning) == ("pending", False, False)

    # Upstream pending + local completed -> completed WITH unsubmitted_warning
    r3 = resolve_task_state(
        is_platform=True,
        remote_status="pending",
        local_completion="completed",
        ignored=False,
    )
    assert (r3.status, r3.is_done, r3.unsubmitted_warning) == ("completed", True, True)

    # Non-platform locally completed -> never triggers unsubmitted_warning
    r4 = resolve_task_state(
        is_platform=False,
        remote_status="pending",
        local_completion="completed",
        ignored=False,
    )
    assert (r4.status, r4.is_done, r4.unsubmitted_warning) == ("completed", True, False)

    # ignored=True is strictly independent and never mixed into completed
    r5 = resolve_task_state(
        is_platform=True,
        remote_status="submitted",
        local_completion="completed",
        ignored=True,
    )
    assert (r5.status, r5.is_done, r5.is_ignored, r5.unsubmitted_warning) == ("ignored", False, True, False)

    # Paused / completed track hides steps
    r_paused = resolve_task_state(track_status="paused")
    r_completed = resolve_task_state(track_status="completed")
    r_active = resolve_task_state(track_status="active")
    assert r_paused.hidden_by_track is True and r_paused.visible is False
    assert r_completed.hidden_by_track is True and r_completed.visible is False
    assert r_active.hidden_by_track is False and r_active.visible is True

    # Remote status alias normalization
    assert normalize_remote_status("graded") == "submitted"
    assert normalize_remote_status("returned") == "pending"
    assert normalize_remote_status(None, raw_done=True) == "submitted"
    assert normalize_remote_status(None, raw_done=False) == "pending"
    assert normalize_remote_status(None) == "unknown"


def test_shanghai_due_semantics_date_only_and_midnight():
    # Pure date YYYY-MM-DD -> 23:59:59+08:00, not overdue on that day
    info = parse_due_shanghai("2026-12-10")
    assert info is not None
    assert info.is_date_only is True
    assert info.due_day == "2026-12-10"
    assert info.due_display == "2026-12-10"
    assert info.effective_dt == datetime(2026, 12, 10, 23, 59, 59, tzinfo=SHANGHAI_TZ)

    midday = datetime(2026, 12, 10, 12, 0, 0, tzinfo=SHANGHAI_TZ)
    last_sec = datetime(2026, 12, 10, 23, 59, 59, tzinfo=SHANGHAI_TZ)
    next_day = datetime(2026, 12, 11, 0, 0, 1, tzinfo=SHANGHAI_TZ)
    assert is_overdue("2026-12-10", midday) is False
    assert days_overdue("2026-12-10", midday) is None
    assert is_overdue("2026-12-10", last_sec) is False
    assert is_overdue("2026-12-10", next_day) is True
    assert days_overdue("2026-12-10", next_day) == 1

    # Exact 00:00:00 -> normalized to previous day 23:59:59+08:00 and displayed as prev day 23:59
    midnight_info = parse_due_shanghai("2026-12-10T00:00:00+08:00")
    assert midnight_info is not None
    assert midnight_info.is_date_only is False
    assert midnight_info.due_day == "2026-12-09"
    assert midnight_info.due_display == "2026-12-09 23:59"
    assert format_due_display("2026-12-09T16:00:00Z") == "2026-12-09 23:59"


# --- 2. platform_state.py bug fixes & state transitions ---

def test_platform_state_uncomplete_from_ignored_override_ledger_and_delete_cleanup(isolated_data):
    store = PlatformStateStore(
        lambda u: user_paths.user_dir(u) / "canvas_state.json",
        str,
        cache_filename="canvas_cache.json",
    )
    write_json_file(
        user_paths.user_dir("alice") / "canvas_cache.json",
        [
            {"id": "hw1", "title": "作业1", "course": "算法", "due_ts": "2026-12-10T00:00:00+08:00", "remote_status": "pending"},
            {"id": "hw2", "title": "作业2", "course": "算法", "due_ts": "2026-12-10", "remote_status": "submitted"},
        ],
    )

    # 1. Hide hw1, archive it, then uncomplete(exclusive=True) -> must emit ledger event & clean dirty fields
    store.update("alice", "hide", "hw1", actor="web")
    store.archive_completed("alice")
    cursor = agent_ledger.changes("alice")["cursor"]
    st = store.update("alice", "uncomplete", "hw1", exclusive=True, actor="agent:tok_1")
    assert "hw1" not in st["hidden"]
    assert "hw1" not in (st.get("completed_at") or {})
    assert "hw1" not in (st.get("completed_archived") or [])
    delta = agent_ledger.changes("alice", cursor)
    assert any(
        ev["type"] == "assignment_reopened"
        and ev["entity_id"] == "platform:canvas:hw1"
        and ev["actor"] == "agent:tok_1"
        for ev in delta["events"]
    )

    # 2. update_override & restore must emit ledger events
    cursor2 = agent_ledger.changes("alice")["cursor"]
    store.update_override("alice", "hw1", {"title": "改名作业1"}, actor="web")
    store.update_override("alice", "hw1", restore=True, actor="web")
    delta2 = agent_ledger.changes("alice", cursor2)
    ev_types = [ev["type"] for ev in delta2["events"]]
    assert "platform_assignment_override_updated" in ev_types
    assert "platform_assignment_override_restored" in ev_types
    assert all(ev["entity_id"] == "platform:canvas:hw1" for ev in delta2["events"])

    # 3. Complete hw1 (remote_status=pending) -> unsubmitted_warning=True
    store.update("alice", "complete", "hw1", actor="web")
    # Reopen hw2 (remote_status=submitted) -> stays pending across refresh
    store.update("alice", "uncomplete", "hw2", actor="web")
    loaded = store.load("alice")
    assert "hw2" in loaded.get("reopened", [])

    raw_items = read_json_file(user_paths.user_dir("alice") / "canvas_cache.json", [])
    resp = build_platform_todos_response({"ok": True, "data": raw_items}, loaded)
    by_id = {it["id"]: it for it in resp["data"]}
    assert by_id["hw1"]["done"] is True
    assert by_id["hw1"]["remote_status"] == "pending"
    assert by_id["hw1"]["unsubmitted_warning"] is True
    assert by_id["hw1"]["due_str"] == "2026-12-09 23:59"

    assert by_id["hw2"]["done"] is False
    assert by_id["hw2"]["local_completion"] == "reopened"
    assert by_id["hw2"]["remote_status"] == "submitted"
    assert by_id["hw2"]["unsubmitted_warning"] is False
    assert by_id["hw2"]["due_str"] == "2026-12-10"

    # 4. delete must clean completed / completed_items / reopened / completed_at
    st_del1 = store.update("alice", "delete", "hw1", actor="web")
    assert "hw1" in st_del1["deleted"]
    assert "hw1" not in st_del1["completed"]
    assert "hw1" not in (st_del1.get("completed_items") or {})
    assert "hw1" not in (st_del1.get("completed_at") or {})

    st_del2 = store.update("alice", "delete", "hw2", actor="web")
    assert "hw2" in st_del2["deleted"]
    assert "hw2" not in (st_del2.get("reopened") or [])


# --- 3. agent_ledger.py snapshot decoupling & unified entity_id ---

def test_ledger_snapshot_decoupling_legacy_migration_and_entity_ids(isolated_data):
    user_dir = user_paths.user_dir("alice")
    # Seed a legacy agent_changes.json with embedded snapshot
    legacy = {
        "epoch": "ep1",
        "sequence": 1,
        "preferences_version": 0,
        "events": [],
        "snapshots": {
            "canvas": {
                "items": {
                    "canvas:1": {
                        "title": "旧作业",
                        "course": "高数",
                        "due_ts": "2026-12-10",
                        "url": "",
                        "description": "",
                    }
                },
                "missing": {},
            }
        },
        "health": {"canvas": "connected"},
        "stamps": {"canvas": "2026-12-01T00:00:00+08:00"},
    }
    write_json_file(user_dir / "agent_changes.json", legacy)

    # Lightweight custom_todo event smoothly splits legacy snapshots into agent_snapshots.json
    ev = agent_ledger.record_entity_event("alice", "custom_todo", "created", "custom:42:deadbeef1234", {"title": "买书"}, actor="web")
    assert ev["entity_id"] == "custom:42"
    assert ev["id"] == "custom:42"

    changes_doc = read_json_file(user_dir / "agent_changes.json", {})
    snaps_doc = read_json_file(user_dir / "agent_snapshots.json", {})
    assert changes_doc["snapshots"] == {}
    assert "canvas" in snaps_doc
    assert "canvas:1" in snaps_doc["canvas"]["items"]

    # Subsequent lightweight todo event does NOT touch agent_snapshots.json
    snap_mtime_before = (user_dir / "agent_snapshots.json").stat().st_mtime_ns
    agent_ledger.record_entity_event("alice", "custom_todo", "completed", 42, {"title": "买书"}, actor="web")
    snap_mtime_after = (user_dir / "agent_snapshots.json").stat().st_mtime_ns
    assert snap_mtime_after == snap_mtime_before

    # Diff detection still works against migrated snapshot in agent_snapshots.json
    write_json_file(
        user_dir / "canvas_cache.json",
        [{"id": "1", "title": "旧作业", "course": "高数", "due_ts": "2026-12-12", "url": "", "description": ""}],
    )
    cursor = agent_ledger.changes("alice")["cursor"]
    agent_ledger.record(
        "alice",
        "canvas",
        {"connection_state": "connected", "consecutive_failures": 0, "last_attempt_at": "2026-12-02T00:00:00+08:00"},
        successful=True,
    )
    delta = agent_ledger.changes("alice", cursor)
    assert any(
        e["type"] == "deadline_changed" and e["entity_id"] == "platform:canvas:1"
        for e in delta["events"]
    )
    assert read_json_file(user_dir / "agent_changes.json", {})["snapshots"] == {}

    # Canonical entity_id contract across all entity types
    assert agent_ledger.canonical_entity_id("platform_assignment", "canvas:assignment:8", source="canvas") == "platform:canvas:assignment:8"
    assert agent_ledger.canonical_entity_id("custom_todo", "custom:42:abcdef012345") == "custom:42"
    assert agent_ledger.canonical_entity_id("recurring_todo", "3:2026-12-10") == "recurring:3:2026-12-10"
    assert agent_ledger.canonical_entity_id("track", 7) == "track:7"
    assert agent_ledger.canonical_entity_id("tag", 9) == "tag:9"
    assert agent_ledger.canonical_entity_id("schedule_item", "one_off:5") == "schedule:one_off:5"
    assert agent_ledger.canonical_entity_id("timetable", "anything") == "timetable:courses"
    assert agent_ledger.canonical_entity_id("preferences", "anything") == "preferences:agent"


# --- 4. agent_v2.py & workspace.py semantic fixes ---

def test_agent_v2_date_only_not_overdue_track_filtering_warning_and_entity_id(workspace):
    client, headers = workspace
    tok = _issue_full_token(client, headers)
    today = datetime.now(SHANGHAI_TZ).date()
    today_iso = today.isoformat()
    yesterday_iso = (today - timedelta(days=1)).isoformat()

    # 1. Pure-date task due today must land in due_today (NOT overdue), yesterday in overdue
    c_today = _tool(client, tok, "create_task", {"title": "今日纯日期任务", "due_at": today_iso}).get_json()
    c_yest = _tool(client, tok, "create_task", {"title": "昨日纯日期任务", "due_at": yesterday_iso}).get_json()
    assert c_today["days_overdue"] is None
    assert c_yest["days_overdue"] == 1

    # 2. Track step under paused/completed track must be hidden in list_tasks & get_overview
    tr_paused = _tool(client, tok, "manage_track", {"action": "create", "name": "暂停主线"}).get_json()["track"]
    tr_done = _tool(client, tok, "manage_track", {"action": "create", "name": "完成主线"}).get_json()["track"]
    tr_active = _tool(client, tok, "manage_track", {"action": "create", "name": "活跃主线"}).get_json()["track"]
    step_paused = _tool(client, tok, "create_task", {"title": "暂停主线步骤", "track_id": tr_paused["id"]}).get_json()
    step_done = _tool(client, tok, "create_task", {"title": "完成主线步骤", "track_id": tr_done["id"]}).get_json()
    step_active = _tool(client, tok, "create_task", {"title": "活跃主线步骤", "track_id": tr_active["id"]}).get_json()
    _tool(client, tok, "manage_track", {"action": "pause", "id": tr_paused["id"]})
    _tool(client, tok, "manage_track", {"action": "complete", "id": tr_done["id"]})

    # 3. Platform item with remote_status=pending completed locally -> unsubmitted_warning=True
    write_json_file(
        user_paths.user_dir("alice") / "canvas_cache.json",
        [
            {
                "id": "canvas:hw_warn",
                "title": "未交但本地勾完成",
                "course": "计网",
                "due_ts": f"{today_iso}T23:59:00+08:00",
                "remote_status": "pending",
            }
        ],
    )
    upd_resp = _tool(client, tok, "update_assignment", {"id": "canvas:hw_warn", "status": "completed"})
    assert upd_resp.status_code == 200
    upd = upd_resp.get_json()
    assert upd["status"] == "completed"
    assert upd["remote_status"] == "pending"
    assert upd["unsubmitted_warning"] is True

    ov = _tool(client, tok, "get_overview").get_json()
    summary = ov["tasks_summary"]
    assert any(t["id"] == c_today["id"] for t in summary["due_today"])
    assert not any(t["id"] == c_today["id"] for t in summary["overdue"])
    assert any(t["id"] == c_yest["id"] for t in summary["overdue"])

    all_listed = _tool(client, tok, "list_tasks", {"status": "all"}).get_json()["tasks"]
    listed_ids = {t["id"] for t in all_listed}
    assert step_active["id"] in listed_ids
    assert step_paused["id"] not in listed_ids
    assert step_done["id"] not in listed_ids

    warn_row = next(t for t in all_listed if t["id"] == "canvas:hw_warn")
    assert warn_row["remote_status"] == "pending"
    assert warn_row["unsubmitted_warning"] is True

    # 4. Ledger custom_todo events use unified custom:<id> (no :<hash> suffix)
    events = agent_ledger.changes("alice", "initial:0")["events"]
    custom_events = [e for e in events if e.get("entity_type") == "custom_todo"]
    assert custom_events
    for ev in custom_events:
        eid = ev["entity_id"]
        assert eid.startswith("custom:")
        assert eid.count(":") == 1


def test_frontend_ignored_split_unsubmitted_warning_and_shanghai_tz_browser(live_app, browser):
    from playwright.sync_api import expect
    from test_visual_regression import register_dashboard_user

    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        register_dashboard_user(page, live_app, "p2a")
        # A late bootstrap response would replace the projected Canvas rows mid-click.
        page.wait_for_function(
            "() => window.__bootstrapDone === true && Object.values(platformRequests).every(n => n === 0)"
        )

        today_iso = datetime.now(SHANGHAI_TZ).date().isoformat()
        projected = build_platform_todos_response(
            {
                "ok": True,
                "data": [
                    {
                        "id": "canvas:done_unsub",
                        "title": "本地已勾未交作业",
                        "course": "操作系统",
                        "due_ts": f"{today_iso}T23:59:00+08:00",
                        "remote_status": "pending",
                    },
                    {
                        "id": "canvas:ignored_hw",
                        "title": "被忽略的作业",
                        "course": "操作系统",
                        "due_ts": f"{today_iso}T23:59:00+08:00",
                        "remote_status": "pending",
                    },
                ],
                "sync": {"connection_state": "connected"},
            },
            {
                "hidden": ["canvas:ignored_hw"],
                "highlighted": [],
                "deleted": [],
                "completed": ["canvas:done_unsub"],
                "overrides": {},
            },
        )
        page.evaluate("(payload) => { applyCanvasTodos(payload); renderUnifiedList({ immediate: true }); }", projected)

        # Ignored group is separate from completed group
        completed_group = page.locator('#todo-list .todo-group[data-group-key="completed"]')
        ignored_group = page.locator('#todo-list .todo-group[data-group-key="ignored"]')
        expect(completed_group).to_be_visible()
        expect(ignored_group).to_be_visible()

        # Expand both groups and verify contents
        completed_group.locator(".todo-group-heading").click()
        ignored_group.locator(".todo-group-heading").click()
        expect(completed_group).to_contain_text("本地已勾未交作业")
        expect(completed_group).not_to_contain_text("被忽略的作业")
        expect(completed_group.locator(".todo-unsubmitted-warning")).to_contain_text("本地已勾 · 平台未交")
        expect(ignored_group).to_contain_text("被忽略的作业")
        expect(ignored_group).not_to_contain_text("本地已勾未交作业")

        # Verify todoDueDate & todoDeadlineState lock to Asia/Shanghai (UTC 16:30 -> next day 00:30 Shanghai)
        tz_check = page.evaluate("""() => {
            const item = { due_ts: '2026-12-31T16:30:00Z', due_str: '2027-01-01 00:30' };
            const d = todoDueDate(item);
            const state = todoDeadlineState(item);
            const midnightItem = { due_ts: '2026-12-10T00:00:00+08:00', due_str: '2026-12-09 23:59' };
            const mState = todoDeadlineState(midnightItem);
            return {
                dueDateIso: d ? d.toISOString() : null,
                stateDay: state.day,
                midnightDay: mState.day,
            };
        }""")
        assert tz_check["stateDay"] == "2027-01-01"
        assert tz_check["dueDateIso"] == "2026-12-31T16:00:00.000Z"  # 2027-01-01T00:00:00+08:00
        assert tz_check["midnightDay"] == "2026-12-09"
    finally:
        page.close()


def test_completed_items_snapshot_preserves_item_type_and_remote_status_after_upstream_drop(isolated_data):
    store = PlatformStateStore(
        lambda u: user_paths.user_dir(u) / "haoke_state.json",
        int,
        cache_filename="haoke_cache.json",
    )
    write_json_file(
        user_paths.user_dir("alice") / "haoke_cache.json",
        [
            {
                "id": 301,
                "title": "第3周课件",
                "course": "操作系统",
                "due_ts": "2026-12-10T23:59:00+08:00",
                "type": "资料",
                "item_type": "material",
                "remote_status": "pending",
            },
            {
                "id": 302,
                "title": "随堂小测",
                "course": "操作系统",
                "due_ts": "2026-12-10T23:59:00+08:00",
                "type": "测验",
                "item_type": "quiz",
                "remote_status": "submitted",
            },
        ],
    )

    store.update("alice", "complete", 301, actor="web")
    store.update("alice", "complete", 302, actor="web")
    loaded = store.load("alice")
    assert loaded["completed_items"]["301"]["item_type"] == "material"
    assert loaded["completed_items"]["301"]["remote_status"] == "pending"
    assert loaded["completed_items"]["302"]["item_type"] == "quiz"
    assert loaded["completed_items"]["302"]["remote_status"] == "submitted"

    # Simulate both items disappearing from upstream cache
    resp = build_platform_todos_response({"ok": True, "data": []}, loaded)
    by_id = {it["id"]: it for it in resp["data"]}
    assert by_id[301]["item_type"] == "material"
    assert by_id[301]["remote_status"] == "pending"
    assert by_id[301]["unsubmitted_warning"] is True
    assert by_id[302]["item_type"] == "quiz"
    assert by_id[302]["remote_status"] == "submitted"
    assert by_id[302]["unsubmitted_warning"] is False


def test_agent_ledger_snapshot_preserves_item_type_and_remote_status(isolated_data):
    user_dir = user_paths.user_dir("alice")
    write_json_file(
        user_dir / "haoke_cache.json",
        [
            {
                "id": 501,
                "title": "章节测验",
                "course": "算法",
                "due_ts": "2026-12-20T23:59:00+08:00",
                "item_type": "quiz",
                "remote_status": "pending",
                "url": "",
                "description": "",
            }
        ],
    )
    agent_ledger.record(
        "alice",
        "haoke",
        {"connection_state": "connected", "consecutive_failures": 0, "last_attempt_at": "2026-12-10T00:00:00+08:00"},
        successful=True,
    )
    snaps = read_json_file(user_dir / "agent_snapshots.json", {})
    item_snap = snaps["haoke"]["items"]["haoke:501"]
    assert item_snap["item_type"] == "quiz"
    assert item_snap["remote_status"] == "pending"

    cursor = agent_ledger.changes("alice")["cursor"]
    agent_ledger.record_local_state("alice", "haoke", 501, action="complete", actor="web")
    delta = agent_ledger.changes("alice", cursor)
    ev = delta["events"][-1]
    assert ev["type"] == "assignment_completed"
    assert ev["item_type"] == "quiz"
    assert ev["remote_status"] == "pending"
