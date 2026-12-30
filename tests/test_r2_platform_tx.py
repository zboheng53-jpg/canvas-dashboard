"""Stage R2 Wave 2B: Platform & Auth Domain WAL crash-recovery and idempotency tests.

Covers:
- platform_state (`update`, `set_tracking`, `update_override`, coalesced `update_and_track`)
- platform_sync (`record_result` crash between `agent_snapshots.json` and `agent_changes.json`,
  compact WAL without cache blobs, `mark_disconnected`, `mark_connected`, `mark_unconfigured`,
  partial sync crash/recovery)
- `clear_platform_data` mid-delete recovery + 100x idempotency + preflight fail-closed
- `canvas_auth._migrate_state_from_cache` sequential non-nested file locking
- `agent_auth` token create/revoke WAL index recovery (never leaks raw token into WAL)
- `platform_http.start_refresh` account-lock + revision guard
- `routes/bootstrap.py` ETag recovery before computing weak ETag (no stale 304)
- Unrecoverable ledger `resync_required=True` + subsequent clean recovery
"""
from pathlib import Path
from unittest.mock import Mock

import pytest

import agent_auth
import agent_ledger
import app as dashboard_app
import auth
import canvas_auth
import external_subtasks
import haoke_client
import http_sync
import platform_http
import platform_state
import platform_sync
import storage
import sync_credibility
import tx_wal
import user_paths
import zhixuemeng_client
from platform_state import PlatformStateStore
from storage import JsonFileCorruptionError, read_json_file, write_json_file
from test_action_workspace import workspace
from test_agent_v2 import issue, tool


def _crash_at(target_point: str):
    def hook(point: str, ctx: dict):
        if point == target_point:
            raise tx_wal.SimulatedCrashError(f"crash at {point}")
    return hook


def _replay_wal_100x(username: str, wal_bytes: bytes, *, data_dir=None, base_dir=None):
    wal_path = tx_wal.wal_path_for(username, data_dir=data_dir, base_dir=base_dir)
    for _ in range(100):
        wal_path.write_bytes(wal_bytes)
        assert tx_wal.recover_pending_tx(username, data_dir=data_dir, base_dir=base_dir) is True
        assert not wal_path.exists()


# =====================================================================
# 1. platform_state WAL crash recovery & 100x idempotency
# =====================================================================


@pytest.mark.parametrize("failpoint", ["after_wal_write", "after_primary_write", "before_ledger_write", "after_ledger_write"])
def test_platform_state_update_crash_recovery_and_100x_idempotency(workspace, failpoint):
    folder = user_paths.user_dir("alice")
    write_json_file(
        folder / "haoke_cache.json",
        [
            {"id": 101, "title": "高数作业1", "course": "高数", "due_ts": "2026-07-15T23:59:00+08:00"},
            {"id": 102, "title": "高数作业2", "course": "高数", "due_ts": "2026-07-16T23:59:00+08:00"},
        ],
    )
    cursor = agent_ledger.changes("alice")["cursor"]
    store = haoke_client._state_store

    with tx_wal.failpoint_hook(_crash_at(failpoint)):
        with pytest.raises(tx_wal.SimulatedCrashError):
            store.update("alice", "complete", 101, note="已交", actor="web")

    wal_path = tx_wal.wal_path_for("alice")
    assert wal_path.exists()
    wal_bytes = wal_path.read_bytes()

    # First read automatically recovers pending WAL
    state = store.load("alice")
    assert 101 in state["completed"]
    assert state["notes"]["101"] == "已交"
    assert not wal_path.exists()

    # Unrelated item edit after recovery must NEVER be clobbered by 100x replay of item 101's WAL
    store.update("alice", "highlight", 102)
    _replay_wal_100x("alice", wal_bytes)

    final_state = store.load("alice")
    assert final_state["completed"] == [101]
    assert final_state["highlighted"] == [102]
    assert final_state["notes"] == {"101": "已交"}

    events = agent_ledger.changes("alice", cursor)["events"]
    completed_events = [e for e in events if e["type"] == "assignment_completed" and e["id"] == "haoke:101"]
    assert len(completed_events) == 1
    assert completed_events[0]["note"] == "已交"


def test_platform_state_tracking_and_override_crash_recovery_and_100x_idempotency(workspace):
    store = haoke_client._state_store
    cursor = agent_ledger.changes("alice")["cursor"]

    # set_tracking crash between primary and ledger
    with tx_wal.failpoint_hook(_crash_at("before_ledger_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            store.set_tracking("alice", 201, tracking_state="snoozed", snooze_until="2026-07-20", review=True, actor="agent:t1")
    wal_bytes_track = tx_wal.wal_path_for("alice").read_bytes()
    _replay_wal_100x("alice", wal_bytes_track)

    # update_override crash between primary and ledger
    with tx_wal.failpoint_hook(_crash_at("before_ledger_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            store.update_override("alice", 201, {"title": "自定义标题"}, actor="web")
    wal_bytes_override = tx_wal.wal_path_for("alice").read_bytes()
    _replay_wal_100x("alice", wal_bytes_override)

    st = store.load("alice")
    assert st["tracking"]["201"]["tracking_state"] == "snoozed"
    assert st["tracking"]["201"]["snooze_until"] == "2026-07-20"
    assert st["overrides"]["201"]["title"] == "自定义标题"

    events = agent_ledger.changes("alice", cursor)["events"]
    assert sum(1 for e in events if e["type"] == "platform_assignment_tracking_updated") == 1
    assert sum(1 for e in events if e["type"] == "platform_assignment_override_updated") == 1


def test_platform_state_update_and_track_coalesces_writes_and_recovers_idempotently(workspace, monkeypatch):
    folder = user_paths.user_dir("alice")
    write_json_file(
        folder / "haoke_cache.json",
        [{"id": 301, "title": "合并测试作业", "course": "线代", "due_ts": "2026-07-18T23:59:00+08:00", "remote_status": "submitted"}],
    )
    cursor = agent_ledger.changes("alice")["cursor"]
    store = haoke_client._state_store

    # Count disk writes on happy path: 1 state write + 1 ledger write (inside 1 WAL tx)
    writes = []
    real_write = storage.write_json_file

    def spy_write(path, data, **kw):
        writes.append(path.name)
        return real_write(path, data, **kw)

    monkeypatch.setattr(storage, "write_json_file", spy_write)
    state = store.update_and_track(
        "alice",
        301,
        completed=True,
        tracking_state="someday",
        reviewed=True,
        actor="agent:tok_coal",
    )
    assert 301 in state["completed"]
    assert state["tracking"]["301"]["tracking_state"] == "someday"
    assert state["tracking"]["301"]["last_reviewed_at"] is not None
    assert writes.count("haoke_state.json") == 1
    assert writes.count("agent_changes.json") == 1

    events = agent_ledger.changes("alice", cursor)["events"]
    assert [e["type"] for e in events] == ["assignment_completed", "platform_assignment_tracking_updated"]
    assert all(e["actor"] == "agent:tok_coal" for e in events)

    # Crash between primary and ledger on coalesced update_and_track -> recovers both events, 0 duplicates on 100x replay
    cursor2 = agent_ledger.changes("alice")["cursor"]
    with tx_wal.failpoint_hook(_crash_at("before_ledger_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            store.update_and_track(
                "alice",
                301,
                completed=False,
                tracking_state="snoozed",
                snooze_until="2026-07-25",
                reviewed=True,
                actor="web",
            )
    wal_bytes = tx_wal.wal_path_for("alice").read_bytes()
    _replay_wal_100x("alice", wal_bytes)

    st2 = store.load("alice")
    assert 301 not in st2["completed"]
    assert 301 in st2["reopened"]
    assert st2["tracking"]["301"]["tracking_state"] == "snoozed"
    assert st2["tracking"]["301"]["snooze_until"] == "2026-07-25"

    events2 = agent_ledger.changes("alice", cursor2)["events"]
    assert [e["type"] for e in events2] == ["assignment_reopened", "platform_assignment_tracking_updated"]


# =====================================================================
# 2. platform_sync WAL: crash between agent_snapshots & agent_changes
# =====================================================================


def test_platform_sync_crash_between_snapshots_and_ledger_emits_zero_dropped_and_zero_duplicate_events(workspace):
    """Critical R2 invariant: crashing AFTER agent_snapshots.json update and BEFORE agent_changes.json
    must still emit all diff events on recovery (0 dropped) and emit 0 duplicates across 100x replays.
    Also verifies .tx_wal.json stays compact (no full cache blobs embedded).
    """
    folder = user_paths.user_dir("alice")
    cache_path = folder / "haoke_cache.json"

    # Initial baseline sync with 2 items + one large description to verify WAL stays compact.
    big_desc = "X" * 8000
    item1 = {"id": 1, "title": "作业1", "course": "自动控制", "due_ts": "2026-07-10", "description": big_desc}
    item2 = {"id": 2, "title": "作业2", "course": "自动控制", "due_ts": "2026-07-12", "description": big_desc}
    write_json_file(cache_path, [item1, item2])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)

    # First missing pass for item2 so next sync triggers assignment_removed + deadline_changed + assignment_added
    write_json_file(cache_path, [item1])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    cursor = agent_ledger.changes("alice")["cursor"]

    # Sync #3: item1 deadline changes, item2 is removed (2nd miss), item3 is added.
    item1_moved = {**item1, "due_ts": "2026-07-15"}
    item3 = {"id": 3, "title": "作业3", "course": "自动控制", "due_ts": "2026-07-20", "description": big_desc}
    write_json_file(cache_path, [item1_moved, item3])

    # Crash right AFTER agent_snapshots.json was persisted, BEFORE agent_changes.json!
    real_ledger_update = agent_ledger.locked_json_update
    ledger_path = agent_ledger._path("alice")

    def crash_before_changes(path, default, fn):
        if Path(path) == ledger_path:
            raise tx_wal.SimulatedCrashError("crash after snapshots before changes")
        return real_ledger_update(path, default, fn)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", crash_before_changes)
        with pytest.raises(tx_wal.SimulatedCrashError):
            platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)

    wal_path = tx_wal.wal_path_for("alice")
    assert wal_path.exists()
    wal_bytes = wal_path.read_bytes()

    # Verify WAL is compact and does NOT embed full cache blobs / descriptions
    assert big_desc.encode("utf-8") not in wal_bytes
    assert len(wal_bytes) < 4096

    # Confirm agent_snapshots.json was ALREADY updated on disk before the crash!
    with tx_wal.skip_wal_recovery(folder):
        snaps_mid_crash = read_json_file(folder / "agent_snapshots.json", {})
        assert set(snaps_mid_crash["haoke"]["items"].keys()) == {"haoke:1", "haoke:3"}
        assert snaps_mid_crash["haoke"]["items"]["haoke:1"]["due_ts"] == "2026-07-15"
        ledger_mid_crash = read_json_file(folder / "agent_changes.json", {})
        assert not any(ev["type"] == "deadline_changed" for ev in ledger_mid_crash["events"])

    # Trigger recovery via agent_ledger.changes -> ALL 3 diff events MUST be emitted (0 dropped!)
    delta = agent_ledger.changes("alice", cursor)
    assert not wal_path.exists()
    types = [e["type"] for e in delta["events"]]
    assert sorted(types) == ["assignment_added", "assignment_removed", "deadline_changed"]

    # 100x repeated recovery -> 0 duplicate events and identical snapshot!
    _replay_wal_100x("alice", wal_bytes)
    delta_after = agent_ledger.changes("alice", cursor)
    assert [e["type"] for e in delta_after["events"]] == types
    assert len(delta_after["events"]) == 3


@pytest.mark.parametrize("tamper", [False, True])
def test_sync_recovery_publishes_only_verified_cache_and_matching_delta(workspace, tamper):
    path = user_paths.user_dir("alice") / "haoke_cache.json"
    old = {"id": 1, "title": "旧", "course": "高数"}
    write_json_file(path, [old])
    original = path.read_bytes()
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True, attempt_seq=1)
    cursor = agent_ledger.changes("alice")["cursor"]
    with tx_wal.failpoint_hook(_crash_at("after_primary_write")), pytest.raises(tx_wal.SimulatedCrashError):
        platform_sync.commit_sync_writeback(
            "alice", "haoke", attempt_seq=2, attempt_started_at=None,
            outcome=sync_credibility.SyncOutcome("haoke", "complete_success", has_cache=True),
            write_cache_fn=lambda: write_json_file(path, [old, {**old, "id": 2, "title": "新增"}]),
        )
    pending = path.with_name(".haoke_cache.json.pending")
    assert path.read_bytes() == original and pending.is_file()
    if tamper:
        pending.write_bytes(b"[]")
        with pytest.raises(JsonFileCorruptionError):
            tx_wal.recover_pending_tx("alice")
        assert path.read_bytes() == original and tx_wal.has_pending_wal("alice")
        return
    assert tx_wal.recover_pending_tx("alice")
    assert not pending.exists()
    assert [row["id"] for row in read_json_file(path, [])] == [1, 2]
    delta = agent_ledger.changes("alice", cursor)
    assert [e["id"] for e in delta["events"] if e["type"] == "assignment_added"] == ["haoke:2"]


def test_platform_sync_partial_disconnect_connect_crash_recovery(workspace):
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="read")["token"]
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "haoke_cache.json", [{"id": 1, "title": "A", "course": "高数", "due_ts": None}])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    prior_success = platform_sync.get("alice", "haoke")["last_success_at"]
    cursor = agent_ledger.changes("alice")["cursor"]

    # Partial sync crash before ledger -> recovery preserves R1 partial state + emits platform_offline(partial)
    with tx_wal.failpoint_hook(_crash_at("before_ledger_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            platform_sync.record_result(
                "alice",
                "haoke",
                ok=False,
                has_cache=True,
                partial=True,
                failed_courses=["高数"],
                error_code="sync_incomplete",
                error_message="好课部分课程同步失败（高数）",
            )
    wal_partial = tx_wal.wal_path_for("alice").read_bytes()
    _replay_wal_100x("alice", wal_partial)

    st = platform_sync.get("alice", "haoke")
    assert st["data_state"] == "partial"
    assert st["failed_courses"] == ["高数"]
    assert st["last_success_at"] == prior_success
    ov = tool(client, token, "get_overview").get_json()
    assert ov["platforms"]["haoke"]["freshness"] == "partial"
    assert "haoke" in ov["degraded_sources"]

    # Disconnect crash after primary -> recovery emits platform_offline(disconnected) once
    with tx_wal.failpoint_hook(_crash_at("after_primary_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            platform_sync.mark_disconnected("alice", "haoke", has_cache=True)
    wal_disc = tx_wal.wal_path_for("alice").read_bytes()
    _replay_wal_100x("alice", wal_disc)

    assert platform_sync.get("alice", "haoke")["connection_state"] == "disconnected"
    events = agent_ledger.changes("alice", cursor)["events"]
    assert [e["state"] for e in events if e["type"] == "platform_offline"] == ["partial", "disconnected"]

    # Reconnect crash after WAL write -> recovers cleanly
    with tx_wal.failpoint_hook(_crash_at("after_wal_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            platform_sync.mark_connected("alice", "haoke")
    assert platform_sync.get("alice", "haoke")["connection_state"] == "connected"
    assert platform_sync.get("alice", "haoke")["failed_courses"] == []


# =====================================================================
# 3. clear_platform_data WAL mid-delete recovery & 100x idempotency
# =====================================================================


@pytest.mark.parametrize("failpoint", ["after_primary_write", "after_secondary_write"])
def test_clear_platform_data_mid_delete_crash_recovery_and_100x_idempotency(workspace, failpoint):
    client, headers = workspace
    folder = user_paths.user_dir("alice")

    # Seed both canvas and haoke data; clearing canvas must never touch haoke.
    write_json_file(folder / "config.json", {
        "calendar_feed_url": "https://canvas.example.edu/feed.ics",
        "canvas_connection_revision": 2,
        "haoke_username": "keep_me",
        "haoke_password_encrypted": "enc",
    })
    write_json_file(folder / "canvas_cache.json", [{"id": "canvas:assignment:1", "title": "待清除", "due_ts": None}])
    write_json_file(folder / "canvas_state.json", {"completed": ["canvas:assignment:1"], "hidden": [], "highlighted": [], "deleted": [], "overrides": {}})
    write_json_file(folder / "haoke_cache.json", [{"id": 9, "title": "保留好课", "due_ts": None}])
    external_subtasks.save_subtasks("alice", "canvas", "canvas:assignment:1", [{"id": 1, "text": "子步骤"}])
    external_subtasks.save_subtasks("alice", "haoke", "9", [{"id": 1, "text": "保留子步骤"}])
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=True)
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)

    with tx_wal.failpoint_hook(_crash_at(failpoint)):
        with pytest.raises(tx_wal.SimulatedCrashError):
            client.delete("/api/platform/canvas/data", headers=headers)

    wal_path = tx_wal.wal_path_for("alice")
    assert wal_path.exists()
    wal_bytes = wal_path.read_bytes()

    # Next read triggers full forward recovery
    assert platform_sync.get("alice", "canvas")["connection_state"] == "unconfigured"
    assert not wal_path.exists()
    assert not (folder / "canvas_cache.json").exists()
    assert not (folder / "canvas_state.json").exists()
    assert external_subtasks.load_subtasks("alice", "canvas", "canvas:assignment:1") == []
    assert "canvas" not in read_json_file(folder / "agent_snapshots.json", {})
    assert not any(ev["source"] == "canvas" for ev in read_json_file(folder / "agent_changes.json", {})["events"])

    # Haoke untouched
    assert (folder / "haoke_cache.json").exists()
    assert external_subtasks.load_subtasks("alice", "haoke", "9")[0]["text"] == "保留子步骤"
    assert read_json_file(folder / "config.json", {})["haoke_username"] == "keep_me"
    rev_after_first = read_json_file(folder / "config.json", {})["canvas_connection_revision"]
    assert rev_after_first == 3

    # 100x repeated recovery does NOT bump canvas_connection_revision again or corrupt haoke
    _replay_wal_100x("alice", wal_bytes)
    assert read_json_file(folder / "config.json", {})["canvas_connection_revision"] == rev_after_first
    assert read_json_file(folder / "config.json", {})["haoke_username"] == "keep_me"


# =====================================================================
# 4. canvas_auth._migrate_state_from_cache sequential non-nested locking
# =====================================================================


def test_canvas_migration_uses_sequential_file_locks_without_nesting(isolated_data, monkeypatch):
    auth.register("alice", "password1")
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "canvas_cache.json", [{"id": 7, "title": "旧项", "url": "https://canvas.edu/assignments/42"}])
    write_json_file(folder / "canvas_state.json", {
        "completed": ["7"],
        "hidden": [],
        "highlighted": [],
        "deleted": [],
        "overrides": {"7": {"title": "改名"}},
    })
    write_json_file(folder / "external_subtasks.json", {"canvas:7": {"subtasks": [{"id": 1, "text": "步骤"}]}})
    write_json_file(folder / "schedule_items.json", {"recurring": [], "one_off": [{"id": 1, "action_ref": "canvas:7"}]})

    depth = {"cur": 0, "max": 0}
    real_locked = canvas_auth.locked_json_update

    def tracked_locked_update(path, default, fn):
        depth["cur"] += 1
        depth["max"] = max(depth["max"], depth["cur"])
        try:
            return real_locked(path, default, fn)
        finally:
            depth["cur"] -= 1

    monkeypatch.setattr(canvas_auth, "locked_json_update", tracked_locked_update)
    migrated = canvas_auth.cached_items("alice")
    assert depth["max"] == 1, f"Nested locked_json_update detected (max depth={depth['max']})"
    assert migrated[0]["id"] == "canvas:assignment:42"
    assert canvas_auth.load_state("alice")["completed"] == ["canvas:assignment:42"]
    assert "canvas:canvas:assignment:42" in read_json_file(folder / "external_subtasks.json", {})
    assert read_json_file(folder / "schedule_items.json", {})["one_off"][0]["action_ref"] == "canvas:canvas:assignment:42"


# =====================================================================
# 5. agent_auth WAL index sync recovery & 100x idempotency
# =====================================================================


def test_agent_auth_create_and_revoke_wal_recovery_and_no_raw_token_in_wal(isolated_data):
    auth.register("alice", "password1")
    wal_path = tx_wal.wal_path_for("alice")
    index_path = isolated_data / "agent_token_index.json"

    # 1. Crash during create_token AFTER agent_token.json, BEFORE agent_token_index.json
    captured_raw = {}
    orig_create = agent_auth.secrets.token_urlsafe

    def deterministic_token(n):
        tok = orig_create(n)
        captured_raw["raw"] = f"{agent_auth.TOKEN_PREFIX}{tok}"
        return tok

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(agent_auth.secrets, "token_urlsafe", deterministic_token)
        with tx_wal.failpoint_hook(_crash_at("after_primary_write")):
            with pytest.raises(tx_wal.SimulatedCrashError):
                agent_auth.create_token("alice", name="CrashCreate", protocol=2, tier="read")

    raw_token = captured_raw["raw"]
    assert wal_path.exists()
    wal_bytes_create = wal_path.read_bytes()

    # Security invariant: raw plaintext token must NEVER be persisted in WAL
    assert raw_token.encode("utf-8") not in wal_bytes_create

    # Index does not yet contain the token before recovery
    with tx_wal.skip_wal_recovery(user_paths.user_dir("alice")):
        pre_index = read_json_file(index_path, {}) if index_path.exists() else {}
        assert agent_auth._token_hash(raw_token) not in pre_index

    # resolve_token recovers the pending WAL and resolves the newly created token!
    resolved = agent_auth.resolve_token(raw_token)
    assert resolved is not None
    assert resolved["username"] == "alice"
    assert not wal_path.exists()
    assert agent_auth._token_hash(raw_token) in read_json_file(index_path, {})

    # 100x replay of create WAL emits 0 duplicate token entries
    _replay_wal_100x("alice", wal_bytes_create)
    assert len(agent_auth.get_token_info("alice")["tokens"]) == 1

    # 2. Crash during revoke_token AFTER agent_token.json, BEFORE removing from agent_token_index.json
    with tx_wal.failpoint_hook(_crash_at("after_primary_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            agent_auth.revoke_token("alice", resolved["token_id"])

    assert wal_path.exists()
    wal_bytes_revoke = wal_path.read_bytes()

    # resolve_token reads users/alice/agent_token.json -> auto-recovers WAL, removes stale index entry, returns None
    assert agent_auth.resolve_token(raw_token) is None
    assert not wal_path.exists()
    assert agent_auth._token_hash(raw_token) not in read_json_file(index_path, {})

    # 100x replay of revoke WAL is cleanly idempotent
    _replay_wal_100x("alice", wal_bytes_revoke)
    assert agent_auth.get_token_info("alice")["has_token"] is False

    # Corrupt index file fails closed instead of silently swallowing
    index_path.write_bytes(b"{corrupt-index")
    with pytest.raises(JsonFileCorruptionError):
        agent_auth.create_token("alice", name="ShouldFailClosed", protocol=2, tier="read")


# =====================================================================
# 6. platform_http account lock + revision guard
# =====================================================================


def test_platform_http_refresh_aborts_status_publish_when_revision_changes_mid_fetch(isolated_data, monkeypatch):
    auth.register("alice", "password1")
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "config.json", {"zhixuemeng_connection_revision": 1})
    monkeypatch.setattr(zhixuemeng_client, "has_token", lambda u: True)

    def mutating_fetch(username, force_fetch=True):
        # Simulate user disconnecting/reconnecting while network fetch was in flight
        write_json_file(folder / "config.json", {"zhixuemeng_connection_revision": 2})
        return {"ok": True, "items": [], "cached": False, "sync_complete": True}

    monkeypatch.setattr(zhixuemeng_client, "fetch_assignments", mutating_fetch)
    monkeypatch.setattr(http_sync, "submit_http_sync", lambda u, p, fn, **kw: (fn(), True)[1])

    assert platform_http.start_refresh("alice", "zhixuemeng") is True
    # Because revision bumped during fetch, stale status MUST NOT be published
    assert platform_sync.get("alice", "zhixuemeng")["last_attempt_at"] is None


# =====================================================================
# 7. routes/bootstrap.py recovers WAL before computing ETag (no stale 304)
# =====================================================================


def test_bootstrap_recovers_pending_wal_before_computing_etag(workspace):
    client, _ = workspace
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "haoke_cache.json", [{"id": 77, "title": "Bootstrap测试", "course": "计网", "due_ts": None}])

    # Capture initial ETag when item 77 is NOT completed
    resp1 = client.get("/api/bootstrap?view=overview")
    assert resp1.status_code == 200
    etag1 = resp1.headers["ETag"]
    item_before = next(i for i in resp1.get_json()["platforms"]["haoke"]["data"] if i["id"] == 77)
    assert not item_before.get("done")

    # Crash right AFTER WAL write (BEFORE primary write!) so haoke_state.json hasn't changed yet
    with tx_wal.failpoint_hook(_crash_at("after_wal_write")):
        with pytest.raises(tx_wal.SimulatedCrashError):
            haoke_client._state_store.update("alice", "complete", 77)
    assert tx_wal.has_pending_wal("alice")

    # Calling /api/bootstrap with old ETag MUST recover WAL first, compute new ETag, and return 200 (NOT 304!)
    resp2 = client.get("/api/bootstrap?view=overview", headers={"If-None-Match": etag1})
    assert resp2.status_code == 200
    assert resp2.headers["ETag"] != etag1
    assert not tx_wal.has_pending_wal("alice")
    item_after = next(i for i in resp2.get_json()["platforms"]["haoke"]["data"] if i["id"] == 77)
    assert item_after.get("done") is True


# =====================================================================
# 8. Unrecoverable ledger forces resync_required=True then recovers cleanly
# =====================================================================


def test_unrecoverable_ledger_on_platform_state_and_sync_forces_resync_then_heals(workspace, monkeypatch):
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="full_collaborate")["token"]
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "haoke_cache.json", [{"id": 501, "title": "恢复测试", "course": "OS", "due_ts": None}])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    cursor = tool(client, token, "get_overview").get_json()["cursor"]

    # Inject persistent ledger write error on agent_changes.json
    real_locked = agent_ledger.locked_json_update

    def fail_ledger_only(path, default, fn):
        if path == agent_ledger._path("alice"):
            raise OSError("persistent disk full on agent_changes.json")
        return real_locked(path, default, fn)

    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", fail_ledger_only)
        with pytest.raises(agent_ledger.LedgerWriteError):
            haoke_client._state_store.update("alice", "complete", 501)

        # WAL is retained with ledger="failed"
        assert tx_wal.has_pending_wal("alice")
        wal_data = read_json_file(tx_wal.wal_path_for("alice"), {})
        assert wal_data["steps"]["primary"] == "done"
        assert wal_data["steps"]["ledger"] == "failed"

        # Agent polling while ledger is unrecoverable MUST get resync_required=True
        poll_broken = tool(client, token, "list_changes", {"cursor": cursor}).get_json()
        assert poll_broken.get("resync_required") is True

    # Once ledger heals, next poll recovers WAL cleanly and forces resync on pre-fault cursor
    poll_healed = tool(client, token, "list_changes", {"cursor": cursor}).get_json()
    assert poll_healed.get("resync_required") is True
    assert not tx_wal.has_pending_wal("alice")

    # Overview establishes new stable cursor and sees completed state
    ov = tool(client, token, "get_overview").get_json()
    clean_poll = tool(client, token, "list_changes", {"cursor": ov["cursor"]}).get_json()
    assert not clean_poll.get("resync_required")
    assert clean_poll["has_changes"] is False


# =====================================================================
# 9. Regression tests for verifier #30 findings (isolation, snapshots
#    OSError degradation, clear_platform revision check, deleted=False)
# =====================================================================


def test_agent_auth_corrupt_user_wal_isolated_and_invalid_token_no_all_user_scan(isolated_data, monkeypatch):
    auth.register("aaa_corrupt", "password1")
    auth.register("zzz_victim", "password1")

    # Seed valid indexed token for aaa_corrupt and zzz_victim so agent_token_index.json exists
    aaa_token = agent_auth.create_token("aaa_corrupt", name="AAA", protocol=2, tier="read")
    agent_auth.create_token("zzz_victim", name="ZZZ0", protocol=2, tier="read")

    # Corrupt aaa_corrupt's WAL
    aaa_wal = tx_wal.wal_path_for("aaa_corrupt")
    aaa_wal.write_bytes(b"{corrupt-wal")

    # Crash a new token creation for zzz_victim AFTER agent_token.json, BEFORE agent_token_index.json
    captured = {}
    orig_urlsafe = agent_auth.secrets.token_urlsafe

    def capture_urlsafe(n):
        tok = orig_urlsafe(n)
        captured["raw"] = f"{agent_auth.TOKEN_PREFIX}{tok}"
        return tok

    with monkeypatch.context() as mp:
        mp.setattr(agent_auth.secrets, "token_urlsafe", capture_urlsafe)
        with tx_wal.failpoint_hook(_crash_at("after_primary_write")):
            with pytest.raises(tx_wal.SimulatedCrashError):
                agent_auth.create_token("zzz_victim", name="ZZZ1", protocol=2, tier="read")

    zzz_new_token = captured["raw"]
    assert tx_wal.has_pending_wal("zzz_victim")

    # Invalid token lookup MUST NOT raise JsonFileCorruptionError from aaa_corrupt's corrupt WAL
    # AND recovers zzz_victim's pending token WAL cleanly without failing!
    assert agent_auth.resolve_token("cda_totally_invalid_token") is None
    resolved_zzz = agent_auth.resolve_token(zzz_new_token)
    assert resolved_zzz is not None
    assert resolved_zzz["username"] == "zzz_victim"
    assert not tx_wal.has_pending_wal("zzz_victim")

    # Steady state: no pending markers remain -> invalid token MUST do zero DATA_DIR/users scans!
    users_dir = isolated_data / "users"
    real_iterdir = Path.iterdir
    users_scans = {"count": 0}

    def spy_iterdir(self):
        if self == users_dir:
            users_scans["count"] += 1
        return real_iterdir(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "iterdir", spy_iterdir)
        assert agent_auth.resolve_token("cda_another_invalid_token") is None
    assert users_scans["count"] == 0

    # aaa_corrupt's corrupt WAL is still preserved and still fails closed for aaa_corrupt itself!
    assert aaa_wal.exists()
    with pytest.raises(JsonFileCorruptionError):
        agent_auth.resolve_token(aaa_token)


def test_platform_sync_snapshot_oserror_respects_suppress_ledger_error_and_degrades_cleanly(workspace, monkeypatch):
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="read")["token"]
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "haoke_cache.json", [{"id": 11, "title": "快照故障测试", "course": "网络", "due_ts": "2026-07-10"}])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    cursor = tool(client, token, "get_overview").get_json()["cursor"]

    write_json_file(folder / "haoke_cache.json", [{"id": 11, "title": "快照故障测试", "course": "网络", "due_ts": "2026-07-15"}])
    snap_path = agent_ledger._snapshots_path("alice")
    real_locked = platform_sync.locked_json_update

    def fail_snapshots_only(path, default, fn):
        if Path(path) == snap_path:
            raise OSError("agent_snapshots.json temporarily read-only")
        return real_locked(path, default, fn)

    with monkeypatch.context() as mp:
        mp.setattr(platform_sync, "locked_json_update", fail_snapshots_only)
        with pytest.raises(agent_ledger.LedgerWriteError):
            platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)

        assert tx_wal.has_pending_wal("alice")
        wal_doc = read_json_file(tx_wal.wal_path_for("alice"), {})
        assert wal_doc["steps"] == {"primary": "done", "secondary": "skipped", "ledger": "failed"}

        # While snapshots I/O error persists, suppress_ledger_error=True, /api/bootstrap, and list_changes degrade cleanly
        assert tx_wal.ensure_recovered("alice", suppress_ledger_error=True) is False

        boot = client.get("/api/bootstrap?view=overview")
        assert boot.status_code == 200
        assert boot.get_json()["platforms"]["haoke"]["sync"]["data_state"] == "fresh"

        poll_resp = tool(client, token, "list_changes", {"cursor": cursor})
        assert poll_resp.status_code == 200
        poll_data = poll_resp.get_json()
        assert poll_data.get("resync_required") is True
        assert poll_data["has_changes"] is False

    # Once snapshot I/O heals, recovery finishes, removes WAL, and updates agent_snapshots.json
    healed = tool(client, token, "list_changes", {"cursor": cursor})
    assert healed.status_code == 200
    assert healed.get_json().get("resync_required") is True
    assert not tx_wal.has_pending_wal("alice")
    assert read_json_file(snap_path, {})["haoke"]["items"]["haoke:11"]["due_ts"] == "2026-07-15"

    # Corrupt agent_snapshots.json STILL fails closed with JsonFileCorruptionError
    snap_path.write_bytes(b"{corrupt-snapshots")
    with pytest.raises(JsonFileCorruptionError):
        platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)


@pytest.mark.parametrize("document", [None, [], {"platforms": []}, {"platforms": {"haoke": []}}])
def test_invalid_sync_status_preserved_before_writes_and_calendar_reads(workspace, document):
    import sync_credibility
    folder = user_paths.user_dir("alice")
    path = folder / "platform_sync_status.json"
    write_json_file(path, document)
    original = path.read_bytes()
    with pytest.raises(JsonFileCorruptionError):
        platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    with pytest.raises(JsonFileCorruptionError):
        sync_credibility.calendar_eligibility_report("alice")
    assert path.read_bytes() == original
    assert list(folder.glob("platform_sync_status.json.corrupt-*"))
    assert not tx_wal.has_pending_wal("alice")


def test_clear_recovers_from_middle_delete_and_old_wal_cannot_erase_reconnection(workspace, monkeypatch):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "canvas_cache.json", [{"id": 1}])
    write_json_file(folder / "canvas_state.json", {"completed": [1]})
    write_json_file(folder / "config.json", {"canvas_connection_revision": 1})
    platform_sync.mark_connected("alice", "canvas")
    real_delete = dashboard_app.delete_file
    def fail_second(path):
        if path.name == "canvas_state.json":
            raise PermissionError("second deletion")
        return real_delete(path)
    with monkeypatch.context() as mp:
        mp.setattr(dashboard_app, "delete_file", fail_second)
        with pytest.raises(PermissionError, match="second deletion"):
            client.delete("/api/platform/canvas/data", headers=headers)
    wal = tx_wal.wal_path_for("alice")
    assert wal.exists() and not (folder / "canvas_cache.json").exists()
    saved = wal.read_bytes()
    assert platform_sync.get("alice", "canvas")["connection_state"] == "unconfigured"
    assert not wal.exists() and not (folder / "canvas_state.json").exists()
    write_json_file(folder / "config.json", {"canvas_connection_revision": 3})
    write_json_file(folder / "canvas_cache.json", [{"id": 2}])
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=True)
    wal.write_bytes(saved)
    assert platform_sync.get("alice", "canvas")["connection_state"] == "connected"
    assert read_json_file(folder / "canvas_cache.json", []) == [{"id": 2}]
    assert "canvas" in read_json_file(folder / "agent_snapshots.json", {})


@pytest.mark.parametrize("platform", ["zhixuemeng", "ketangpai"])
def test_clear_does_not_report_success_if_revocation_failed(workspace, monkeypatch, platform):
    client, headers = workspace
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "config.json", {f"{platform}_token_encrypted": "test-value"})
    write_json_file(folder / f"{platform}_cache.json", {"items": [{"id": 1}]})
    real_write = storage._atomic_write_bytes
    def fail_config(path, *args, **kwargs):
        if path.name == "config.json":
            raise PermissionError("config unavailable")
        return real_write(path, *args, **kwargs)
    monkeypatch.setattr(storage, "_atomic_write_bytes", fail_config)
    with pytest.raises(PermissionError, match="config unavailable"):
        client.delete(f"/api/platform/{platform}/data", headers=headers)
    assert (folder / f"{platform}_cache.json").exists()
    assert not tx_wal.has_pending_wal("alice")


def test_clear_platform_data_revision_check_prevents_false_primary_done_on_revoke_error(workspace, monkeypatch):
    import app as dashboard_app
    import zhihuishu_store

    client, headers = workspace
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "config.json", {"canvas_connection_revision": 5})

    def fail_revoke(username):
        raise OSError("transient config write failure")

    with monkeypatch.context() as mp:
        mp.setattr(dashboard_app, "remove_feed_url", fail_revoke)
        with pytest.raises(OSError, match="transient config write failure"):
            client.delete("/api/platform/canvas/data", headers=headers)

    # Because target_revision=6 was NOT applied (still 5), is_primary_applied returned False
    # and rolled back WAL cleanly instead of falsely stamping steps.primary="done"!
    assert not tx_wal.has_pending_wal("alice")
    assert read_json_file(folder / "config.json", {})["canvas_connection_revision"] == 5

    # Direct verification of _wal_is_clear_platform_primary_applied for both config and zhihuishu revisions
    ctx_canvas = tx_wal.TxContext(
        tx_id="tx_rev_check",
        username="alice",
        user_dir=folder,
        data_dir=folder.parent.parent,
        op_type="clear_platform_data",
        payload={"platform": "canvas", "files": dashboard_app._platform_clear_files("canvas"), "target_revision": 6},
        expected_version=None,
        ledger_events=[],
        recovery_info={},
        steps={},
    )
    assert dashboard_app._wal_is_clear_platform_primary_applied(ctx_canvas) is False
    write_json_file(folder / "config.json", {"canvas_connection_revision": 6})
    assert dashboard_app._wal_is_clear_platform_primary_applied(ctx_canvas) is True

    zhihuishu_store.save_status("alice", {"session": "not_logged_in", "connection_revision": 3})
    ctx_zhs = tx_wal.TxContext(
        tx_id="tx_rev_check_zhs",
        username="alice",
        user_dir=folder,
        data_dir=folder.parent.parent,
        op_type="clear_platform_data",
        payload={"platform": "zhihuishu", "files": dashboard_app._platform_clear_files("zhihuishu"), "target_revision": 4},
        expected_version=None,
        ledger_events=[],
        recovery_info={},
        steps={},
    )
    assert dashboard_app._wal_is_clear_platform_primary_applied(ctx_zhs) is False
    zhihuishu_store.save_status("alice", {"session": "not_logged_in", "connection_revision": 4})
    assert dashboard_app._wal_is_clear_platform_primary_applied(ctx_zhs) is True


def test_platform_state_update_and_track_deleted_false_does_not_shadow_completed_or_hidden(isolated_data):
    auth.register("alice", "password1")
    folder = user_paths.user_dir("alice")
    store = PlatformStateStore(
        lambda u: user_paths.user_dir(u) / "haoke_state.json",
        int,
        cache_filename="haoke_cache.json",
    )
    write_json_file(folder / "haoke_cache.json", [{"id": 99, "title": "恢复并完成", "course": "软件工程", "due_ts": None}])
    store.update("alice", "delete", 99)
    assert 99 in store.load("alice")["deleted"]

    cursor = agent_ledger.changes("alice")["cursor"]
    state = store.update_and_track("alice", 99, completed=True, deleted=False, hidden=False, actor="web")
    assert 99 not in state["deleted"]
    assert 99 in state["completed"]
    assert 99 not in state["hidden"]
    events = agent_ledger.changes("alice", cursor)["events"]
    assert [e["type"] for e in events] == ["assignment_completed"]

    # Likewise: deleted=False + hidden=True + completed=False must undelete AND hide (clearing completed)
    store.update("alice", "delete", 99)
    cursor2 = agent_ledger.changes("alice")["cursor"]
    state2 = store.update_and_track("alice", 99, hidden=True, deleted=False, completed=False, actor="web")
    assert 99 not in state2["deleted"]
    assert 99 in state2["hidden"]
    assert 99 not in state2["completed"]
    events2 = agent_ledger.changes("alice", cursor2)["events"]
    assert [e["type"] for e in events2] == ["assignment_ignored"]
