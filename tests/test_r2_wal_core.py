"""Stage R2 Wave 2A tests: Lightweight JSON WAL core, storage hooks, and idempotent ledger.

Covers:
1. All 9 failpoint crash nodes (`before_wal_write` through `during_recovery`).
2. Real subprocess `os._exit(137)` hard-kill crash + cold recovery in a fresh process.
3. Core write failure rollback vs secondary/ledger failure retention + `resync_required`.
4. 100x repeated recovery idempotency (0 duplicate ops, 0 duplicate ledger events,
   0 double-bumped preferences_version, survival past MAX_EVENTS rotation, never
   overwrites newer edits).
5. Corrupt, wrong-shape, unknown-op, and tampered-checksum WAL fail-closed with `.corrupt-*`.
6. Cross-account mismatch (wrong username, reused username with new account_id,
   missing account_id on registered account) -> fail-closed, 0 mis-recovery.
7. Concurrent WAL writers + storage readers -> 0 lost updates, 0 deadlocks.
8. `agent_ledger.py` snapshot-before-ledger order, safe legacy snapshot split order,
   and `record_batch` single-write atomicity + idempotency.
9. Empirical p50/p95 WAL write overhead measurement (<= 10 ms target).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest

import agent_ledger
import auth
import storage
import tx_wal
import user_paths
from storage import JsonFileCorruptionError, locked_json_update, read_json_file, write_json_file


# =====================================================================
# Shared deterministic test WAL handler (primary + secondary + ledger)
# =====================================================================


def _primary_path(u_dir: Path) -> Path:
    return u_dir / "wal_test_primary.json"


def _secondary_path(u_dir: Path) -> Path:
    return u_dir / "wal_test_secondary.json"


def _make_demo_handler(call_log: list[str] | None = None) -> tx_wal.TxHandler:
    """Idempotent version-guarded handler touching primary + secondary + ledger."""

    def is_primary_applied(ctx: tx_wal.TxContext) -> bool:
        p = _primary_path(ctx.user_dir)
        if not p.exists():
            return False
        data = read_json_file(p, {"items": {}})
        item = data.get("items", {}).get(ctx.payload["item_key"])
        return isinstance(item, dict) and item.get("updated_at") == ctx.payload["post_updated_at"]

    def apply_primary(ctx: tx_wal.TxContext):
        if call_log is not None:
            call_log.append(f"primary:{'recover' if ctx.recovering else 'exec'}")
        p = _primary_path(ctx.user_dir)
        key = ctx.payload["item_key"]
        expected_ts = (ctx.expected_version or {}).get("expected_updated_at")
        post_ts = ctx.payload["post_updated_at"]
        mode = ctx.payload.get("mode", "create")

        def mutate(data):
            items = data.setdefault("items", {})
            existing = items.get(key)
            if mode == "create":
                if existing is not None:
                    return data  # already created; never duplicate or overwrite newer edit
                items[key] = {
                    "id": key,
                    "value": ctx.payload["value"],
                    "updated_at": post_ts,
                }
            else:
                if existing is None:
                    return data
                if existing.get("updated_at") == post_ts:
                    return data  # already applied
                if expected_ts is not None and existing.get("updated_at") != expected_ts:
                    return data  # newer edit exists -> NEVER overwrite
                items[key] = {
                    "id": key,
                    "value": ctx.payload["value"],
                    "updated_at": post_ts,
                }
            return data

        locked_json_update(p, {"items": {}}, mutate)
        return {"id": key, "value": ctx.payload["value"], "updated_at": post_ts}

    def apply_secondary(ctx: tx_wal.TxContext):
        if call_log is not None:
            call_log.append(f"secondary:{'recover' if ctx.recovering else 'exec'}")
        s = _secondary_path(ctx.user_dir)
        key = ctx.payload["item_key"]
        post_ts = ctx.payload["post_updated_at"]
        expected_ts = (ctx.expected_version or {}).get("expected_updated_at")

        def mutate(data):
            mirror = data.setdefault("mirror", {})
            existing = mirror.get(key)
            if existing is not None:
                if existing.get("updated_at") == post_ts:
                    return data
                if expected_ts is not None and existing.get("updated_at") != expected_ts:
                    return data  # protect newer edit
            mirror[key] = {"value": ctx.payload["value"], "updated_at": post_ts}
            return data

        locked_json_update(s, {"mirror": {}}, mutate)

    return tx_wal.TxHandler(
        apply_primary=apply_primary,
        apply_secondary=apply_secondary,
        is_primary_applied=is_primary_applied,
    )


@pytest.fixture
def registered_alice(isolated_data):
    ok, err = auth.register("alice", "secret123")
    assert ok, err
    return isolated_data


@pytest.fixture
def demo_op():
    op_type = "test_r2_demo_op"
    log: list[str] = []
    tx_wal.register_handler(op_type, _make_demo_handler(log))
    try:
        yield op_type, log
    finally:
        tx_wal.unregister_handler(op_type)


def _run_demo_create(username: str, op_type: str, key: str, value: str, *, include_prefs: bool = False):
    post_ts = f"2026-07-09T12:00:00+{key}"
    events = [
        {
            "kind": "entity",
            "entity_type": "custom_todo",
            "action": "created",
            "entity_id": key,
            "payload": {"title": value},
            "actor": "web",
        }
    ]
    if include_prefs:
        events.append({"kind": "preferences", "changed_fields": ["habit"], "actor": "web"})

    def plan():
        return tx_wal.TxPlan(
            payload={"mode": "create", "item_key": key, "value": value, "post_updated_at": post_ts},
            ledger_events=events,
            expected_version={"entity_file": "wal_test_primary.json", "entity_key": key, "expected_updated_at": None, "post_updated_at": post_ts},
            recovery_info={"primary_file": "wal_test_primary.json", "secondary_files": ["wal_test_secondary.json"], "ledger_required": True},
        )

    return tx_wal.execute_tx(username, op_type, plan_fn=plan)


# =====================================================================
# 1. All 9 failpoint crash nodes + automatic recovery on next read
# =====================================================================


@pytest.mark.parametrize(
    "crash_point",
    [
        "before_wal_write",
        "after_wal_write",
        "before_primary_write",
        "after_primary_write",
        "before_secondary_write",
        "after_secondary_write",
        "before_ledger_write",
        "after_ledger_write",
    ],
)
def test_crash_at_every_write_failpoint_recovers_cleanly_on_next_read(registered_alice, demo_op, crash_point):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    def hook(point, ctx):
        if point == crash_point:
            raise tx_wal.SimulatedCrashError(f"crash@{point}")

    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            _run_demo_create("alice", op_type, "101", "完成实验", include_prefs=True)

    if crash_point == "before_wal_write":
        # Crash before WAL persisted -> zero side effects, no WAL left on disk.
        assert not wal_path.exists()
        assert not _primary_path(u_dir).exists()
        assert not _secondary_path(u_dir).exists()
        assert read_json_file(u_dir / "agent_changes.json", {"events": []})["events"] == []
        return

    # Crash after WAL persisted -> WAL must remain on disk until next access.
    assert wal_path.exists()

    # Any normal storage read for this user triggers automatic recovery BEFORE returning data!
    secondary = read_json_file(_secondary_path(u_dir), {"mirror": {}})
    assert not wal_path.exists()
    assert secondary["mirror"]["101"]["value"] == "完成实验"

    primary = read_json_file(_primary_path(u_dir), {"items": {}})
    assert primary["items"]["101"]["value"] == "完成实验"

    ledger = read_json_file(u_dir / "agent_changes.json", {})
    assert ledger["preferences_version"] == 1
    assert len(ledger["events"]) == 2
    assert [ev["type"] for ev in ledger["events"]] == ["custom_todo_created", "preferences_updated"]


@pytest.mark.parametrize("recovery_stage", ["start", "primary", "secondary", "ledger", "before_unlink"])
def test_crash_during_recovery_converges_cleanly_on_retry(registered_alice, demo_op, recovery_stage):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    # Crash right after WAL write first.
    with tx_wal.failpoint_hook(lambda pt, ctx: (_ for _ in ()).throw(tx_wal.SimulatedCrashError()) if pt == "after_wal_write" else None):
        with pytest.raises(tx_wal.SimulatedCrashError):
            _run_demo_create("alice", op_type, "202", "二次崩溃恢复", include_prefs=True)
    assert wal_path.exists()

    # Now crash DURING recovery at `recovery_stage`.
    def crash_recovery(point, ctx):
        if point == "during_recovery" and ctx.get("stage") == recovery_stage:
            raise tx_wal.SimulatedCrashError(f"crash@recovery:{recovery_stage}")

    with tx_wal.failpoint_hook(crash_recovery):
        with pytest.raises(tx_wal.SimulatedCrashError):
            read_json_file(_primary_path(u_dir), {"items": {}})
    assert wal_path.exists()

    # Subsequent read completes recovery with 0 duplicates.
    primary = read_json_file(_primary_path(u_dir), {"items": {}})
    assert not wal_path.exists()
    assert primary["items"]["202"]["value"] == "二次崩溃恢复"
    assert read_json_file(_secondary_path(u_dir), {})["mirror"]["202"]["value"] == "二次崩溃恢复"
    ledger = read_json_file(u_dir / "agent_changes.json", {})
    assert ledger["preferences_version"] == 1
    assert len(ledger["events"]) == 2


# =====================================================================
# 2. Real subprocess os._exit(137) hard-kill + cold-process recovery
# =====================================================================


def test_real_subprocess_hard_exit_and_cold_process_recovery(tmp_path):
    """Spawn subprocess 1 that hard-exits via os._exit(137) after primary write,
    then spawn cold subprocess 2 that recovers automatically on read_json_file via lazy import.
    """
    repo_root = Path(__file__).resolve().parent.parent
    helper_mod_dir = tmp_path / "cold_mod"
    helper_mod_dir.mkdir()
    (helper_mod_dir / "cold_demo_handler.py").write_text(
        """
import tx_wal
from storage import locked_json_update

def _apply_primary(ctx):
    p = ctx.user_dir / "cold_primary.json"
    locked_json_update(p, {}, lambda d: {**d, ctx.payload["k"]: ctx.payload["v"]})

def _apply_secondary(ctx):
    s = ctx.user_dir / "cold_secondary.json"
    locked_json_update(s, {}, lambda d: {**d, ctx.payload["k"]: ctx.payload["v"]})

tx_wal.register_handler("cold_subprocess_op", _apply_primary, secondary=_apply_secondary)
""",
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    env = {
        **os.environ,
        "CANVAS_DASHBOARD_DATA_DIR": str(data_dir),
        "PYTHONPATH": os.pathsep.join([str(repo_root), str(helper_mod_dir)]),
    }

    # Subprocess 1: register alice, run WAL tx, hard-kill via os._exit(137) right after primary write!
    crash_script = """
import os
import auth
import tx_wal
import cold_demo_handler  # registers handler

ok, err = auth.register("alice", "secret123")
assert ok, err

def hook(point, ctx):
    if point == "after_primary_write":
        os._exit(137)

tx_wal.set_failpoint_hook(hook)
tx_wal.execute_tx(
    "alice",
    "cold_subprocess_op",
    plan_fn=lambda: tx_wal.TxPlan(
        payload={"k": "task1", "v": "survived_sigkill"},
        ledger_events=[{
            "kind": "entity",
            "entity_type": "custom_todo",
            "action": "created",
            "entity_id": "1",
            "payload": {"title": "hard kill task"},
            "actor": "web",
        }],
    ),
)
"""
    p1 = subprocess.run([sys.executable, "-c", crash_script], env=env, capture_output=True, text=True, timeout=30)
    assert p1.returncode == 137, f"expected hard-kill 137, got {p1.returncode}: {p1.stderr}"

    alice_dir = data_dir / "users" / "alice"
    assert (alice_dir / ".tx_wal.json").exists()
    assert (alice_dir / "cold_primary.json").exists()
    assert not (alice_dir / "cold_secondary.json").exists()
    assert not (alice_dir / "agent_changes.json").exists()

    # Subprocess 2: COLD process (does NOT import cold_demo_handler; registers lazy map then calls read_json_file!)
    recover_script = """
import json
import tx_wal
import user_paths
from storage import read_json_file

# Register lazy module mapping (just like built-in domain ops in _LAZY_HANDLER_MODULES)
tx_wal.register_lazy_module("cold_subprocess_op", "cold_demo_handler")

u_dir = user_paths.user_dir("alice")
secondary = read_json_file(u_dir / "cold_secondary.json", {})
ledger = read_json_file(u_dir / "agent_changes.json", {})
print(json.dumps({
    "wal_exists": (u_dir / ".tx_wal.json").exists(),
    "secondary": secondary,
    "event_count": len(ledger.get("events", [])),
    "first_title": ledger["events"][0]["title"] if ledger.get("events") else None,
}))
"""
    p2 = subprocess.run([sys.executable, "-c", recover_script], env=env, capture_output=True, text=True, timeout=30)
    assert p2.returncode == 0, f"cold recovery failed: {p2.stderr}"
    out = json.loads(p2.stdout.strip())
    assert out["wal_exists"] is False
    assert out["secondary"] == {"task1": "survived_sigkill"}
    assert out["event_count"] == 1
    assert out["first_title"] == "hard kill task"


# =====================================================================
# 3. Runtime failure semantics: core rollback vs secondary/ledger retain
# =====================================================================


def test_core_primary_runtime_failure_rolls_back_wal_cleanly(registered_alice, demo_op):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    def fail_primary(point, ctx):
        if point == "before_primary_write":
            raise OSError("disk full before primary replace")

    with tx_wal.failpoint_hook(fail_primary):
        with pytest.raises(OSError, match="disk full"):
            _run_demo_create("alice", op_type, "301", "不应写入")

    # Core write failed before landing -> WAL rolled back so next read does NOT apply it!
    assert not wal_path.exists()
    assert read_json_file(_primary_path(u_dir), {"items": {}}) == {"items": {}}
    assert read_json_file(_secondary_path(u_dir), {"mirror": {}}) == {"mirror": {}}
    assert read_json_file(u_dir / "agent_changes.json", {"events": []})["events"] == []


def test_corrupt_primary_and_failing_is_primary_applied_never_falsely_mark_primary_done(registered_alice, demo_op):
    """Regression for verifier #20:
    (a) Corrupt primary raising JsonFileCorruptionError must unlink WAL cleanly so repairing
        primary never executes phantom secondary/ledger writes.
    (b) Non-corrupt primary failure where is_primary_applied also raises (status uncertain)
        must retain WAL with steps.primary == 'pending' (NEVER 'done') so recovery re-runs
        idempotent apply_primary.
    """
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME
    primary_file = _primary_path(u_dir)

    # (a) Corrupt primary file -> JsonFileCorruptionError -> WAL unlinked, zero phantom replay after repair.
    primary_file.write_bytes(b"{corrupt primary")
    with pytest.raises(JsonFileCorruptionError):
        _run_demo_create("alice", op_type, "305", "不应幽灵写入")
    assert not wal_path.exists()

    # Repair primary file to clean empty state -> next read must NOT execute phantom secondary/ledger!
    write_json_file(primary_file, {"items": {}})
    assert read_json_file(_secondary_path(u_dir), {"mirror": {}}) == {"mirror": {}}
    assert read_json_file(u_dir / "agent_changes.json", {"events": []})["events"] == []

    # (b) Transient primary error where is_primary_applied ALSO raises -> WAL retained with primary="pending".
    uncertain_op = "test_r2_uncertain_primary"
    calls = {"primary": 0, "secondary": 0}
    should_fail = {"primary": True}

    def apply_p(ctx: tx_wal.TxContext):
        calls["primary"] += 1
        if should_fail["primary"]:
            raise OSError("transient primary I/O failure")
        locked_json_update(primary_file, {"items": {}}, lambda d: {"items": {**d["items"], "u1": {"value": "ok"}}})

    def apply_s(ctx: tx_wal.TxContext):
        calls["secondary"] += 1
        locked_json_update(_secondary_path(u_dir), {"mirror": {}}, lambda d: {"mirror": {**d["mirror"], "u1": {"value": "ok"}}})

    def flaky_check(ctx: tx_wal.TxContext) -> bool:
        raise OSError("cannot stat primary during check")

    tx_wal.register_handler(
        uncertain_op,
        tx_wal.TxHandler(apply_primary=apply_p, apply_secondary=apply_s, is_primary_applied=flaky_check),
    )
    try:
        with pytest.raises(OSError, match="transient primary"):
            tx_wal.execute_tx(
                "alice",
                uncertain_op,
                plan_fn=lambda: tx_wal.TxPlan(
                    payload={"k": "u1"},
                    ledger_events=[{"kind": "entity", "entity_type": "custom_todo", "action": "created", "entity_id": "u1"}],
                ),
            )
        assert wal_path.exists()
        wal_doc = json.loads(wal_path.read_text(encoding="utf-8"))
        assert wal_doc["steps"]["primary"] == "pending"

        # Once transient I/O heals, recovery re-runs apply_primary AND apply_secondary + ledger cleanly!
        should_fail["primary"] = False
        recovered_primary = read_json_file(primary_file, {"items": {}})
        assert not wal_path.exists()
        assert recovered_primary["items"]["u1"]["value"] == "ok"
        assert read_json_file(_secondary_path(u_dir), {})["mirror"]["u1"]["value"] == "ok"
        assert calls["primary"] == 2 and calls["secondary"] == 1
    finally:
        tx_wal.unregister_handler(uncertain_op)


def test_record_batch_per_item_tx_id_survives_512_event_rotation(registered_alice):
    """Per-item tx_id without top-level tx_id is recorded in applied_tx_ids and survives rotation."""
    u_dir = user_paths.user_dir("alice")
    items = [
        {"kind": "entity", "entity_type": "custom_todo", "action": "created", "entity_id": "a1", "tx_id": "tx_item_a"},
        {"kind": "entity", "entity_type": "custom_todo", "action": "updated", "entity_id": "a1", "tx_id": "tx_item_a"},
        {"kind": "entity", "entity_type": "custom_todo", "action": "created", "entity_id": "b1", "tx_id": "tx_item_b"},
    ]
    first = agent_ledger.record_batch("alice", items)
    assert len(first) == 3
    doc = read_json_file(u_dir / "agent_changes.json", {})
    assert "tx_item_a" in doc["applied_tx_ids"] and "tx_item_b" in doc["applied_tx_ids"]

    # Rotate events past MAX_EVENTS=512
    filler = [
        {"kind": "entity", "entity_type": "custom_todo", "action": "updated", "entity_id": str(i)}
        for i in range(550)
    ]
    agent_ledger.record_batch("alice", filler, tx_id="tx_fill_rot")
    seq_before = read_json_file(u_dir / "agent_changes.json", {})["sequence"]

    # Replaying per-item tx_ids produces 0 duplicates!
    agent_ledger.record_batch("alice", items)
    assert read_json_file(u_dir / "agent_changes.json", {})["sequence"] == seq_before


def test_secondary_runtime_failure_retains_wal_and_recovers_on_next_access(registered_alice, demo_op):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    def fail_secondary(point, ctx):
        if point == "before_secondary_write":
            raise OSError("transient secondary I/O error")

    with tx_wal.failpoint_hook(fail_secondary):
        with pytest.raises(OSError, match="transient secondary"):
            _run_demo_create("alice", op_type, "302", "主写入已落盘")

    # Primary committed -> WAL MUST be retained with primary marked done.
    assert wal_path.exists()
    wal_doc = json.loads(wal_path.read_text(encoding="utf-8"))
    assert wal_doc["steps"]["primary"] == "done"
    assert wal_doc["steps"]["secondary"] == "failed"

    # Next read finishes secondary + ledger and removes WAL.
    sec = read_json_file(_secondary_path(u_dir), {"mirror": {}})
    assert not wal_path.exists()
    assert sec["mirror"]["302"]["value"] == "主写入已落盘"
    ledger = read_json_file(u_dir / "agent_changes.json", {})
    assert len(ledger["events"]) == 1


def test_unrecoverable_ledger_forces_resync_required_then_recovers_when_healed(registered_alice, demo_op, monkeypatch):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    # Establish baseline cursor before fault.
    _run_demo_create("alice", op_type, "400", "基线")
    baseline_cursor = agent_ledger.changes("alice")["cursor"]

    # Inject sustained ledger write failure.
    real_locked = agent_ledger.locked_json_update
    ledger_path = agent_ledger._path("alice")

    def fail_ledger_only(path, default, fn):
        if Path(path) == ledger_path:
            raise OSError("ledger disk read-only")
        return real_locked(path, default, fn)

    with monkeypatch.context() as mp:
        mp.setattr(agent_ledger, "locked_json_update", fail_ledger_only)
        with pytest.raises(agent_ledger.LedgerWriteError):
            _run_demo_create("alice", op_type, "401", "账本写入失败但主数据已写")

        assert wal_path.exists()

        # While ledger remains unrecoverable, Agent incremental poll MUST force resync_required=True!
        poll_while_broken = agent_ledger.changes("alice", cursor=baseline_cursor)
        assert poll_while_broken.get("resync_required") is True
        assert poll_while_broken["has_changes"] is False
        assert wal_path.exists()  # WAL retained for recovery once disk heals

        # Overview baseline call (cursor=None) still works cleanly without crashing.
        overview_meta = agent_ledger.changes("alice")
        assert "cursor" in overview_meta

    # Once disk heals, next poll recovers WAL (flushing missing event + resync epoch) and deletes WAL.
    poll_after_heal = agent_ledger.changes("alice", cursor=baseline_cursor)
    assert not wal_path.exists()
    assert poll_after_heal.get("resync_required") is True
    # Recovered event IS present in agent_changes.json.
    doc = read_json_file(ledger_path, {})
    assert any(ev.get("title") == "账本写入失败但主数据已写" for ev in doc["events"])


# =====================================================================
# 4. 100x repeated recovery idempotency & no-overwrite-newer
# =====================================================================


def test_100x_repeated_recovery_produces_zero_duplicates_and_survives_event_rotation(registered_alice, demo_op):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    # Crash right after WAL write to capture the exact persisted WAL bytes.
    with tx_wal.failpoint_hook(lambda pt, ctx: (_ for _ in ()).throw(tx_wal.SimulatedCrashError()) if pt == "after_wal_write" else None):
        with pytest.raises(tx_wal.SimulatedCrashError):
            _run_demo_create("alice", op_type, "500", "幂等百次测试", include_prefs=True)

    wal_bytes = wal_path.read_bytes()
    tx_id = json.loads(wal_bytes)["tx_id"]

    # Restore and recover the EXACT SAME WAL 100 times!
    for _ in range(100):
        wal_path.write_bytes(wal_bytes)
        assert tx_wal.recover_pending_tx("alice") is True
        assert not wal_path.exists()

    primary = read_json_file(_primary_path(u_dir), {})
    secondary = read_json_file(_secondary_path(u_dir), {})
    ledger = read_json_file(u_dir / "agent_changes.json", {})

    assert list(primary["items"].keys()) == ["500"]
    assert list(secondary["mirror"].keys()) == ["500"]
    assert ledger["sequence"] == 2
    assert ledger["preferences_version"] == 1
    assert len(ledger["events"]) == 2
    assert tx_id in ledger["applied_tx_ids"]

    # Rotate events past MAX_EVENTS (512) with 550 newer events, then replay old tx_id again -> still 0 duplicates!
    batch = [
        {"kind": "entity", "entity_type": "custom_todo", "action": "updated", "entity_id": str(i), "payload": {"title": f"t{i}"}}
        for i in range(550)
    ]
    agent_ledger.record_batch("alice", batch, tx_id="tx_rotate_bulk")
    seq_before = read_json_file(u_dir / "agent_changes.json", {})["sequence"]
    prefs_before = read_json_file(u_dir / "agent_changes.json", {})["preferences_version"]

    wal_path.write_bytes(wal_bytes)
    assert tx_wal.recover_pending_tx("alice") is True
    ledger_after = read_json_file(u_dir / "agent_changes.json", {})
    assert ledger_after["sequence"] == seq_before
    assert ledger_after["preferences_version"] == prefs_before


def test_stale_wal_recovery_never_overwrites_newer_edits(registered_alice, demo_op):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    # Create item at v1.
    _run_demo_create("alice", op_type, "600", "v1")
    v1_ts = read_json_file(_primary_path(u_dir), {})["items"]["600"]["updated_at"]

    # Execute update v1 -> v2, capturing its WAL bytes before unlink.
    captured = {}

    def capture_hook(point, ctx):
        if point == "after_wal_write":
            captured["wal_bytes"] = wal_path.read_bytes()

    with tx_wal.failpoint_hook(capture_hook):
        tx_wal.execute_tx(
            "alice",
            op_type,
            plan_fn=lambda: tx_wal.TxPlan(
                payload={"mode": "update", "item_key": "600", "value": "v2", "post_updated_at": "2026-07-09T12:01:00+08:00"},
                expected_version={"entity_file": "wal_test_primary.json", "entity_key": "600", "expected_updated_at": v1_ts, "post_updated_at": "2026-07-09T12:01:00+08:00"},
                ledger_events=[{"kind": "entity", "entity_type": "custom_todo", "action": "updated", "entity_id": "600", "payload": {"title": "v2"}}],
            ),
        )

    # Now execute newer update v2 -> v3.
    tx_wal.execute_tx(
        "alice",
        op_type,
        plan_fn=lambda: tx_wal.TxPlan(
            payload={"mode": "update", "item_key": "600", "value": "v3", "post_updated_at": "2026-07-09T12:02:00+08:00"},
            expected_version={"entity_file": "wal_test_primary.json", "entity_key": "600", "expected_updated_at": "2026-07-09T12:01:00+08:00", "post_updated_at": "2026-07-09T12:02:00+08:00"},
            ledger_events=[{"kind": "entity", "entity_type": "custom_todo", "action": "updated", "entity_id": "600", "payload": {"title": "v3"}}],
        ),
    )

    seq_before = read_json_file(u_dir / "agent_changes.json", {})["sequence"]

    # Artificially restore older v1->v2 WAL and trigger recovery.
    wal_path.write_bytes(captured["wal_bytes"])
    assert tx_wal.recover_pending_tx("alice") is True

    # v3 MUST remain intact; 0 duplicate ledger events!
    assert read_json_file(_primary_path(u_dir), {})["items"]["600"]["value"] == "v3"
    assert read_json_file(_secondary_path(u_dir), {})["mirror"]["600"]["value"] == "v3"
    assert read_json_file(u_dir / "agent_changes.json", {})["sequence"] == seq_before


# =====================================================================
# 5. Corrupt / tampered / wrong-shape WAL -> fail-closed
# =====================================================================


@pytest.mark.parametrize(
    "case_name,raw_bytes",
    [
        ("malformed_json", b"{corrupt wal"),
        ("wrong_top_shape", b"[]"),
        ("empty_object", b"{}"),
        ("bad_version", json.dumps({"wal_version": 99, "tx_id": "tx_1", "username": "alice", "op_type": "x", "payload": {}, "ledger_events": [], "steps": {}, "recovery_info": {}, "checksum": "abc"}).encode()),
        ("missing_checksum", json.dumps({"wal_version": 1, "tx_id": "tx_1", "username": "alice", "op_type": "x", "payload": {}, "ledger_events": [], "steps": {}, "recovery_info": {}}).encode()),
    ],
)
def test_corrupt_or_wrong_shape_wal_fails_closed_and_preserves_evidence(registered_alice, demo_op, case_name, raw_bytes):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME
    wal_path.write_bytes(raw_bytes)

    with pytest.raises(JsonFileCorruptionError):
        read_json_file(_primary_path(u_dir), {"items": {}})

    # Subsequent writes also refused fail-closed, original WAL untouched, .corrupt-* created!
    with pytest.raises(JsonFileCorruptionError):
        _run_demo_create("alice", op_type, "700", "blocked")

    assert wal_path.exists()
    assert wal_path.read_bytes() == raw_bytes
    corrupt_backups = list(u_dir.glob(".tx_wal.json.corrupt-*"))
    assert corrupt_backups, f"missing .corrupt backup for {case_name}"


def test_tampered_checksum_wal_fails_closed(registered_alice, demo_op):
    op_type, _ = demo_op
    u_dir = user_paths.user_dir("alice")
    wal_path = u_dir / tx_wal.WAL_FILENAME

    with tx_wal.failpoint_hook(lambda pt, ctx: (_ for _ in ()).throw(tx_wal.SimulatedCrashError()) if pt == "after_wal_write" else None):
        with pytest.raises(tx_wal.SimulatedCrashError):
            _run_demo_create("alice", op_type, "701", "original")

    # Tamper payload without updating checksum.
    doc = json.loads(wal_path.read_text(encoding="utf-8"))
    doc["payload"]["value"] = "tampered"
    tampered_bytes = json.dumps(doc).encode("utf-8")
    wal_path.write_bytes(tampered_bytes)

    with pytest.raises(JsonFileCorruptionError):
        read_json_file(_primary_path(u_dir), {"items": {}})
    assert wal_path.read_bytes() == tampered_bytes
    assert list(u_dir.glob(".tx_wal.json.corrupt-*"))


# =====================================================================
# 6. Cross-account mismatch -> fail-closed (0 mis-recovery)
# =====================================================================


def test_cross_account_wrong_username_and_reused_username_account_id_fail_closed(registered_alice, demo_op):
    op_type, _ = demo_op
    ok, err = auth.register("bob", "secret123")
    assert ok, err

    alice_dir = user_paths.user_dir("alice")
    bob_dir = user_paths.user_dir("bob")

    # Case A: Bob's valid WAL copied into Alice's user directory.
    with tx_wal.failpoint_hook(lambda pt, ctx: (_ for _ in ()).throw(tx_wal.SimulatedCrashError()) if pt == "after_wal_write" else None):
        with pytest.raises(tx_wal.SimulatedCrashError):
            _run_demo_create("bob", op_type, "801", "bob_secret")

    bob_wal = (bob_dir / tx_wal.WAL_FILENAME).read_bytes()
    (bob_dir / tx_wal.WAL_FILENAME).unlink()
    (alice_dir / tx_wal.WAL_FILENAME).write_bytes(bob_wal)

    with pytest.raises(JsonFileCorruptionError):
        read_json_file(_primary_path(alice_dir), {"items": {}})
    assert not _primary_path(alice_dir).exists()
    assert list(alice_dir.glob(".tx_wal.json.corrupt-*"))

    # Clean up alice's corrupt WAL for Case B.
    for p in alice_dir.glob(".tx_wal.json*"):
        p.unlink()

    # Case B: Reused username with a DIFFERENT immutable account_id.
    with tx_wal.failpoint_hook(lambda pt, ctx: (_ for _ in ()).throw(tx_wal.SimulatedCrashError()) if pt == "after_wal_write" else None):
        with pytest.raises(tx_wal.SimulatedCrashError):
            _run_demo_create("alice", op_type, "802", "old_alice_data")
    old_alice_wal = (alice_dir / tx_wal.WAL_FILENAME).read_bytes()
    (alice_dir / tx_wal.WAL_FILENAME).unlink()

    # Delete old alice and re-register a brand-new alice (new account_id).
    deleted, derr = auth.delete_account("alice", "secret123", auth.DELETE_CONFIRMATION)
    assert deleted, derr
    ok2, err2 = auth.register("alice", "newpass123")
    assert ok2, err2
    new_alice_dir = user_paths.user_dir("alice")
    (new_alice_dir / tx_wal.WAL_FILENAME).write_bytes(old_alice_wal)

    with pytest.raises(JsonFileCorruptionError):
        read_json_file(_primary_path(new_alice_dir), {"items": {}})
    assert not _primary_path(new_alice_dir).exists()
    assert list(new_alice_dir.glob(".tx_wal.json.corrupt-*"))

    # Case C: Registered user has a valid-checksum WAL with account_id=None.
    for p in new_alice_dir.glob(".tx_wal.json*"):
        p.unlink()
    forged = json.loads(old_alice_wal.decode("utf-8"))
    forged["account_id"] = None
    forged["checksum"] = tx_wal._compute_checksum(forged)
    (new_alice_dir / tx_wal.WAL_FILENAME).write_bytes(json.dumps(forged).encode("utf-8"))

    with pytest.raises(JsonFileCorruptionError):
        read_json_file(_primary_path(new_alice_dir), {"items": {}})
    assert not _primary_path(new_alice_dir).exists()


# =====================================================================
# 7. Concurrent WAL writers & storage readers (0 lost updates)
# =====================================================================


def test_concurrent_wal_writers_and_readers_zero_lost_updates_zero_deadlocks(registered_alice):
    op_type = "test_r2_concurrent_counter"
    u_dir = user_paths.user_dir("alice")
    counter_file = u_dir / "counter.json"

    def apply_primary(ctx: tx_wal.TxContext):
        locked_json_update(
            counter_file,
            {"ids": []},
            lambda d: {"ids": d["ids"] if ctx.payload["entry"] in d["ids"] else [*d["ids"], ctx.payload["entry"]]},
        )

    tx_wal.register_handler(op_type, apply_primary)
    errors: list[BaseException] = []
    stop_readers = threading.Event()
    total_writers = 6
    writes_per_writer = 8

    def writer(worker_id: int):
        try:
            for seq in range(writes_per_writer):
                entry = f"w{worker_id}-{seq}"
                tx_wal.execute_tx(
                    "alice",
                    op_type,
                    plan_fn=lambda e=entry: tx_wal.TxPlan(
                        payload={"entry": e},
                        ledger_events=[{
                            "kind": "entity",
                            "entity_type": "custom_todo",
                            "action": "created",
                            "entity_id": e,
                            "payload": {"title": e},
                        }],
                    ),
                )
        except BaseException as exc:
            errors.append(exc)

    def reader():
        try:
            while not stop_readers.is_set():
                read_json_file(counter_file, {"ids": []})
                agent_ledger.changes("alice")
        except BaseException as exc:
            errors.append(exc)

    try:
        r_threads = [threading.Thread(target=reader) for _ in range(3)]
        w_threads = [threading.Thread(target=writer, args=(i,)) for i in range(total_writers)]
        for t in r_threads:
            t.start()
        for t in w_threads:
            t.start()
        for t in w_threads:
            t.join(timeout=30)
        stop_readers.set()
        for t in r_threads:
            t.join(timeout=10)
    finally:
        tx_wal.unregister_handler(op_type)

    assert not errors, f"concurrent errors: {errors!r}"
    assert not (u_dir / tx_wal.WAL_FILENAME).exists()
    final_ids = read_json_file(counter_file, {"ids": []})["ids"]
    expected = total_writers * writes_per_writer
    assert len(final_ids) == expected
    assert len(set(final_ids)) == expected
    ledger = read_json_file(u_dir / "agent_changes.json", {})
    assert ledger["sequence"] == expected
    assert len(ledger["events"]) == expected


# =====================================================================
# 8. agent_ledger snapshot-before-ledger, legacy migration & batching
# =====================================================================


def test_agent_ledger_writes_snapshots_before_changes_and_preserves_legacy_on_failure(registered_alice, monkeypatch):
    u_dir = user_paths.user_dir("alice")
    write_json_file(
        u_dir / "haoke_cache.json",
        [{"id": 1, "title": "作业A", "course": "数学", "due_ts": "2026-07-15T23:59:00+08:00"}],
    )

    write_order: list[str] = []
    real_atomic = storage._atomic_write_bytes

    def spy_atomic(path, data, *, fsync=True):
        write_order.append(Path(path).name)
        return real_atomic(path, data, fsync=fsync)

    monkeypatch.setattr(storage, "_atomic_write_bytes", spy_atomic)

    status = {
        "connection_state": "connected",
        "data_state": "fresh",
        "last_attempt_at": "2026-07-09T12:00:00+08:00",
        "consecutive_failures": 0,
        "error_code": None,
    }
    agent_ledger.record("alice", "haoke", status, successful=True, attempt=True, tx_id="tx_sync_1")

    assert "agent_snapshots.json" in write_order and "agent_changes.json" in write_order
    assert write_order.index("agent_snapshots.json") < write_order.index("agent_changes.json")

    # Replaying record() with the same tx_id is a strict no-op (0 writes).
    write_order.clear()
    agent_ledger.record("alice", "haoke", status, successful=True, attempt=True, tx_id="tx_sync_1")
    assert write_order == []

    # Legacy embedded snapshots: if writing agent_snapshots.json fails, legacy snapshots MUST stay in agent_changes.json!
    legacy_snaps = {"canvas": {"items": {"canvas:1": {"title": "旧作业"}}, "missing": {}}}
    write_json_file(u_dir / "agent_changes.json", {
        "epoch": "ep_legacy",
        "sequence": 1,
        "preferences_version": 0,
        "events": [],
        "snapshots": legacy_snaps,
        "health": {},
        "stamps": {},
    })

    def fail_snapshots_write(path, data, *, fsync=True):
        if Path(path).name == "agent_snapshots.json":
            raise OSError("snapshot write interrupted")
        return real_atomic(path, data, fsync=fsync)

    with monkeypatch.context() as mp:
        mp.setattr(storage, "_atomic_write_bytes", fail_snapshots_write)
        with pytest.raises(agent_ledger.LedgerWriteError):
            agent_ledger.record_entity_event("alice", "custom_todo", "created", 1, {"title": "触发迁移"})

    # Legacy snapshot was NOT cleared from agent_changes.json because agent_snapshots.json failed!
    still_safe = read_json_file(u_dir / "agent_changes.json", {})
    assert "canvas" in still_safe["snapshots"]

    # Once snapshot writes succeed, migration finishes cleanly and clears agent_changes.json["snapshots"].
    agent_ledger.record_entity_event("alice", "custom_todo", "updated", 1, {"title": "恢复迁移"})
    migrated_snaps = read_json_file(u_dir / "agent_snapshots.json", {})
    assert "canvas" in migrated_snaps
    assert read_json_file(u_dir / "agent_changes.json", {})["snapshots"] == {}


def test_agent_ledger_record_batch_single_write_and_idempotency(registered_alice, monkeypatch):
    u_dir = user_paths.user_dir("alice")
    writes: list[str] = []
    real_atomic = storage._atomic_write_bytes

    def spy_atomic(path, data, *, fsync=True):
        writes.append(Path(path).name)
        return real_atomic(path, data, fsync=fsync)

    monkeypatch.setattr(storage, "_atomic_write_bytes", spy_atomic)

    batch = [
        {"kind": "entity", "entity_type": "custom_todo", "action": "deleted", "entity_id": str(i), "payload": {"id": i}}
        for i in range(1, 6)
    ]
    emitted = agent_ledger.record_batch("alice", batch, tx_id="tx_batch_1")
    assert len(emitted) == 5
    assert writes == ["agent_changes.json"]  # 5 events collapsed into ONE atomic write!

    # Replaying 10 times with the same tx_id appends 0 events.
    for _ in range(10):
        again = agent_ledger.record_batch("alice", batch, tx_id="tx_batch_1")
        assert len(again) == 5

    doc = read_json_file(u_dir / "agent_changes.json", {})
    assert doc["sequence"] == 5
    assert len(doc["events"]) == 5


# =====================================================================
# 9. Empirical p50 / p95 WAL write overhead benchmark (target <= 10 ms)
# =====================================================================


@pytest.mark.perf_budget
def test_wal_write_p95_overhead_within_budget(registered_alice):
    op_type = "test_r2_bench_op"
    u_dir = user_paths.user_dir("alice")
    bench_file = u_dir / "bench.json"
    write_json_file(bench_file, {"v": 0})

    def apply_primary(ctx: tx_wal.TxContext):
        locked_json_update(bench_file, {"v": 0}, lambda d: {"v": ctx.payload["v"]})

    tx_wal.register_handler(op_type, apply_primary)
    try:
        # Warm-up
        for i in range(5):
            locked_json_update(bench_file, {"v": 0}, lambda d, n=i: {"v": n})
            agent_ledger.record_entity_event("alice", "custom_todo", "updated", 1, {"v": i})

        n_runs = 40
        baseline_ms: list[float] = []
        wal_ms: list[float] = []

        for i in range(n_runs):
            t0 = time.perf_counter()
            locked_json_update(bench_file, {"v": 0}, lambda d, n=i: {"v": n})
            agent_ledger.record_entity_event("alice", "custom_todo", "updated", 1, {"v": i})
            baseline_ms.append((time.perf_counter() - t0) * 1000.0)

            t1 = time.perf_counter()
            tx_wal.execute_tx(
                "alice",
                op_type,
                plan_fn=lambda n=i: tx_wal.TxPlan(
                    payload={"v": n},
                    ledger_events=[{
                        "kind": "entity",
                        "entity_type": "custom_todo",
                        "action": "updated",
                        "entity_id": 1,
                        "payload": {"v": n},
                    }],
                ),
            )
            wal_ms.append((time.perf_counter() - t1) * 1000.0)

        baseline_ms.sort()
        wal_ms.sort()
        p50_idx = int(n_runs * 0.50)
        p95_idx = min(n_runs - 1, int(n_runs * 0.95))
        p50_overhead = wal_ms[p50_idx] - baseline_ms[p50_idx]
        p95_overhead = wal_ms[p95_idx] - baseline_ms[p95_idx]
        print(
            f"\nWAL benchmark ({n_runs} runs): "
            f"baseline p50={baseline_ms[p50_idx]:.2f}ms p95={baseline_ms[p95_idx]:.2f}ms | "
            f"WAL p50={wal_ms[p50_idx]:.2f}ms p95={wal_ms[p95_idx]:.2f}ms | "
            f"overhead p50={p50_overhead:.2f}ms p95={p95_overhead:.2f}ms"
        )
        assert p95_overhead <= 10.0, f"WAL p95 overhead {p95_overhead:.2f}ms exceeded 10ms budget"
    finally:
        tx_wal.unregister_handler(op_type)
