"""Stage R5 Part A: End-to-End WAL Crash, Disk-Failure, Concurrency & p95 Acceptance Suite.

Proves every Part 1 / Stage R2 acceptance criterion against REAL domain operations:
1. Forced process termination (`os._exit(137)` in real subprocesses) at EVERY write
   node + cold-process recovery across:
   - Track step completion (`project_store.update_task` / `services.workspace.update_custom_record`)
     across all 6 write nodes (`before_wal_write`..`after_ledger_write`), 0 `projects.json` writes
   - Multi-file cascades: `tag_store.delete_tag` (4 files) & `project_store.manage_record(..., "delete")`
     (`keep_steps=False` & `True`) across `after_primary_write`, `before_secondary_write`,
     `after_secondary_write`, `before_ledger_write`
   - `clear_completed_todos` mid-way subprocess crash + cold-process recovery across all stores
   - `PlatformStateStore.update_and_track`, `platform_sync.record_sync_outcome`, and
     `DELETE /api/platform/<platform>/data` (`clear_platform_data`) subprocess crashes + recovery
2. 100x repeated recovery across real domain ops (create, update + newer edit, delete + floor,
   tag cascade, platform sync, preferences_version): 0 duplicate items, 0 duplicate ledger events,
   0 double-bumped preferences_version, never overwrites newer edits.
3. Disk write failures (`OSError(ENOSPC)` and `PermissionError(EACCES)`) at WAL, primary,
   secondary, and ledger stages + corrupt WAL / corrupt ledger / corrupt resync marker fail-closed
   with `.corrupt-*` preservation.
4. Concurrent edits (multi-thread across all domains AND multi-process sharing temp `DATA_DIR`):
   0 lost updates, 0 deadlocks, exact ledger event count.
5. Cross-account isolation: crash, corrupt WAL, and deleted+re-created username with new
   `account_id` produce 0 cross-account mis-recovery and leave other accounts unaffected.
6. Legacy JSON & legacy HTTP API backward compatibility (pre-WAL files, v3 `projects.json`,
   embedded `snapshots` in `agent_changes.json`, legacy `platform_sync_status.json`).
7. Real-operation p50 / p95 WAL write overhead benchmark (custom todo update & track step
   completion, asserting <= 10 ms p95 overhead target).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time

import pytest

import agent_auth
import agent_ledger
import auth
import external_subtasks
import haoke_client
import platform_sync
import project_store
import recurring_todo_store
import schedule_store
import storage
import sync_credibility
import tag_store
import tx_wal
import user_paths
from platform_state import PlatformStateStore
from services import workspace as workspace_svc
from storage import JsonFileCorruptionError, locked_json_update, read_json_file, write_json_file
from test_action_workspace import workspace
from test_agent_v2 import issue, tool
from time_semantics import SHANGHAI_TZ


REPO_ROOT = Path(__file__).resolve().parent.parent


# =====================================================================
# Shared helpers
# =====================================================================


def _run_py(data_dir: Path, code: str, *, timeout: int = 40) -> subprocess.CompletedProcess:
    """Run a clean Python subprocess isolated to `data_dir` via CANVAS_DASHBOARD_DATA_DIR."""
    env = {
        **os.environ,
        "CANVAS_DASHBOARD_DATA_DIR": str(data_dir),
        "PYTHONPATH": str(REPO_ROOT),
    }
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _crash_once_at(target_point: str, *, op_type: str | None = None):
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
    wal_path = tx_wal.wal_path_for(username)
    for _ in range(100):
        wal_path.write_bytes(wal_bytes)
        assert tx_wal.recover_pending_tx(username) is True
        assert not wal_path.exists()


def _ledger_doc(username: str) -> dict:
    p = user_paths.user_dir(username) / "agent_changes.json"
    return read_json_file(p, {}) if p.exists() else {}


def _ledger_events(username: str) -> list[dict]:
    return list(_ledger_doc(username).get("events") or [])


def _read_todos(username: str) -> list[dict]:
    return read_json_file(user_paths.user_dir(username) / "custom_todos.json", [])


@contextmanager
def _spy_atomic_writes(monkeypatch):
    written: list[str] = []
    real_write = storage._atomic_write_bytes

    def wrapped(path, payload, *, fsync=False):
        written.append(Path(path).name)
        return real_write(path, payload, fsync=fsync)

    monkeypatch.setattr(storage, "_atomic_write_bytes", wrapped)
    yield written


# =====================================================================
# 1. Forced subprocess os._exit(137) at EVERY write node + cold recovery
# =====================================================================


@pytest.mark.parametrize(
    "failpoint",
    [
        "before_wal_write",
        "after_wal_write",
        "before_primary_write",
        "after_primary_write",
        "before_ledger_write",
        "after_ledger_write",
    ],
)
def test_subprocess_hard_exit_track_step_completion_every_write_node(tmp_path, failpoint):
    """Hard-kill subprocess via os._exit(137) at EVERY write node of real track-step completion;
    cold subprocess recovers cleanly with 0 projects.json writes and 0 duplicate ledger events."""
    data_dir = tmp_path / f"data_{failpoint}"

    # Setup subprocess: register alice, create track + step, record projects.json baseline
    setup = _run_py(
        data_dir,
        """
        import json, auth, project_store, user_paths
        ok, err = auth.register("alice", "pw123456")
        assert ok, err
        track = project_store.create_track("alice", {"name": "毕业设计"}, actor="web")
        step = project_store.create_task("alice", track["id"], {"name": "实验复现"}, actor="web")
        p_path = user_paths.user_dir("alice") / "projects.json"
        print(json.dumps({
            "track_id": track["id"],
            "step_id": step["id"],
            "projects_bytes": p_path.read_text(encoding="utf-8"),
            "projects_mtime_ns": p_path.stat().st_mtime_ns,
        }))
        """,
    )
    assert setup.returncode == 0, f"setup failed: {setup.stderr}"
    meta = json.loads(setup.stdout.strip().splitlines()[-1])
    track_id, step_id = meta["track_id"], meta["step_id"]

    # Crash subprocess: complete track step and os._exit(137) at target failpoint
    crash = _run_py(
        data_dir,
        f"""
        import os, project_store, tx_wal
        def hook(point, ctx):
            if point == {failpoint!r} and ctx.get("op_type") == "custom_todo_update":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        project_store.update_task("alice", {track_id}, {step_id}, {{"done": True}}, actor="web")
        """,
    )
    assert crash.returncode == 137, f"expected 137 at {failpoint}, got {crash.returncode}: {crash.stderr}"

    alice_dir = data_dir / "users" / "alice"
    wal_exists_after_crash = (alice_dir / ".tx_wal.json").exists()
    if failpoint == "before_wal_write":
        assert not wal_exists_after_crash
    else:
        assert wal_exists_after_crash

    # Cold subprocess recovery: read via cold import (does not import services.workspace directly!)
    recover = _run_py(
        data_dir,
        f"""
        import json, project_store, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        track = project_store.get_track("alice", {track_id})
        ledger = read_json_file(u_dir / "agent_changes.json", {{}})
        completed_events = [
            e for e in ledger.get("events", [])
            if e.get("entity_type") == "custom_todo" and e.get("action") == "completed"
        ]
        p_path = u_dir / "projects.json"
        print(json.dumps({{
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "done": track["tasks"][0]["done"],
            "completed_count": track["completed_count"],
            "last_progress_at": track["last_progress_at"],
            "completed_events": len(completed_events),
            "projects_bytes": p_path.read_text(encoding="utf-8"),
            "projects_mtime_ns": p_path.stat().st_mtime_ns,
        }}))
        """,
    )
    assert recover.returncode == 0, f"cold recovery failed at {failpoint}: {recover.stderr}"
    res = json.loads(recover.stdout.strip().splitlines()[-1])

    assert res["wal_exists"] is False
    # Zero writes to projects.json in EVERY write node!
    assert res["projects_bytes"] == meta["projects_bytes"]
    assert res["projects_mtime_ns"] == meta["projects_mtime_ns"]

    if failpoint == "before_wal_write":
        assert res["done"] is False
        assert res["completed_count"] == 0
        assert res["last_progress_at"] is None
        assert res["completed_events"] == 0
    else:
        assert res["done"] is True
        assert res["completed_count"] == 1
        assert res["last_progress_at"] is not None
        assert res["completed_events"] == 1


@pytest.mark.parametrize(
    "failpoint",
    [
        "after_primary_write",
        "before_secondary_write",
        "after_secondary_write",
        "before_ledger_write",
    ],
)
def test_subprocess_hard_exit_multi_file_cascades_tag_and_track_delete(tmp_path, failpoint):
    """Hard-kill subprocess across all 4 cascade boundaries for tag_delete & track_delete (keep=False & True)."""
    data_dir = tmp_path / f"cascade_{failpoint}"

    # Seed tag + custom todo + recurring series + 2 tracks with steps
    setup = _run_py(
        data_dir,
        """
        import json, auth, tag_store, project_store, recurring_todo_store
        from services import workspace as ws
        ok, err = auth.register("alice", "pw123456")
        assert ok, err
        tag = tag_store.create_tag("alice", "级联标签", color="teal", actor="web")
        todo, _ = ws.create_custom_record("alice", {"text": "普通待办", "tag_id": tag["id"]}, actor="web")
        rec = recurring_todo_store.create_series("alice", {
            "title": "重复任务", "first_due_date": "2026-12-29", "interval_weeks": 1, "tag_id": tag["id"],
        }, actor="web")
        t_drop = project_store.create_track("alice", {"name": "删除连带主线"}, actor="web")
        s_drop = project_store.create_task("alice", t_drop["id"], {"name": "会被删除步骤"}, actor="web")
        t_keep = project_store.create_track("alice", {"name": "保留步骤主线"}, actor="web")
        s_keep = project_store.create_task("alice", t_keep["id"], {"name": "会被解绑步骤"}, actor="web")
        print(json.dumps({
            "tag_id": tag["id"], "todo_id": todo["id"], "rec_id": rec["id"],
            "t_drop": t_drop["id"], "s_drop": s_drop["id"],
            "t_keep": t_keep["id"], "s_keep": s_keep["id"],
        }))
        """,
    )
    assert setup.returncode == 0, setup.stderr
    ids = json.loads(setup.stdout.strip().splitlines()[-1])

    # 1) Hard-kill tag_store.delete_tag at `failpoint` -> cold recovery finishes custom_todos + recurring + ledger
    c_tag = _run_py(
        data_dir,
        f"""
        import os, tag_store, tx_wal
        def hook(point, ctx):
            if point == {failpoint!r} and ctx.get("op_type") == "tag_delete":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        tag_store.delete_tag("alice", {ids['tag_id']}, actor="web")
        """,
    )
    assert c_tag.returncode == 137, c_tag.stderr

    r_tag = _run_py(
        data_dir,
        f"""
        import json, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        todos = read_json_file(u_dir / "custom_todos.json", [])
        rec = read_json_file(u_dir / "recurring_todos.json", {{}})
        tags = read_json_file(u_dir / "custom_tags.json", {{}})
        ledger = read_json_file(u_dir / "agent_changes.json", {{}})
        tag_dels = [e for e in ledger.get("events", []) if e.get("entity_type") == "tag" and e.get("action") == "deleted"]
        print(json.dumps({{
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "tag_count": len(tags.get("tags", [])),
            "todo_tag": next(t for t in todos if t["id"] == {ids['todo_id']})["tag_id"],
            "rec_tag": next(s for s in rec["series"] if s["id"] == {ids['rec_id']})["tag_id"],
            "tag_del_events": len(tag_dels),
        }}))
        """,
    )
    assert r_tag.returncode == 0, r_tag.stderr
    out_tag = json.loads(r_tag.stdout.strip().splitlines()[-1])
    assert out_tag == {
        "wal_exists": False,
        "tag_count": 0,
        "todo_tag": None,
        "rec_tag": None,
        "tag_del_events": 1,
    }

    # 2) Hard-kill track_delete (keep_steps=False) -> cold recovery deletes s_drop
    c_drop = _run_py(
        data_dir,
        f"""
        import os, project_store, tx_wal
        def hook(point, ctx):
            if point == {failpoint!r} and ctx.get("op_type") == "track_delete":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        project_store.manage_record("alice", {ids['t_drop']}, "delete", keep_steps=False, actor="web")
        """,
    )
    assert c_drop.returncode == 137, c_drop.stderr

    r_drop = _run_py(
        data_dir,
        f"""
        import json, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        todos = read_json_file(u_dir / "custom_todos.json", [])
        ledger = read_json_file(u_dir / "agent_changes.json", {{}})
        dels = [e for e in ledger.get("events", []) if e.get("entity_type") == "track" and e.get("action") == "deleted" and e.get("entity_id") == "track:{ids['t_drop']}"]
        print(json.dumps({{
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "s_drop_present": any(t["id"] == {ids['s_drop']} for t in todos),
            "del_events": len(dels),
        }}))
        """,
    )
    assert r_drop.returncode == 0, r_drop.stderr
    out_drop = json.loads(r_drop.stdout.strip().splitlines()[-1])
    assert out_drop == {"wal_exists": False, "s_drop_present": False, "del_events": 1}

    # 3) Hard-kill track_delete (keep_steps=True) -> cold recovery detaches s_keep (track_id=None)
    c_keep = _run_py(
        data_dir,
        f"""
        import os, project_store, tx_wal
        def hook(point, ctx):
            if point == {failpoint!r} and ctx.get("op_type") == "track_delete":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        project_store.manage_record("alice", {ids['t_keep']}, "delete", keep_steps=True, actor="web")
        """,
    )
    assert c_keep.returncode == 137, c_keep.stderr

    r_keep = _run_py(
        data_dir,
        f"""
        import json, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        todos = read_json_file(u_dir / "custom_todos.json", [])
        s_keep = next(t for t in todos if t["id"] == {ids['s_keep']})
        ledger = read_json_file(u_dir / "agent_changes.json", {{}})
        dels = [e for e in ledger.get("events", []) if e.get("entity_type") == "track" and e.get("action") == "deleted" and e.get("entity_id") == "track:{ids['t_keep']}"]
        print(json.dumps({{
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "track_id": s_keep["track_id"],
            "track_order": s_keep["track_order"],
            "del_events": len(dels),
        }}))
        """,
    )
    assert r_keep.returncode == 0, r_keep.stderr
    out_keep = json.loads(r_keep.stdout.strip().splitlines()[-1])
    assert out_keep == {"wal_exists": False, "track_id": None, "track_order": None, "del_events": 1}


@pytest.mark.parametrize("failpoint", ["after_primary_write", "after_secondary_write"])
def test_subprocess_hard_exit_clear_completed_todos_midway(tmp_path, failpoint):
    """Hard-kill clear_completed_todos mid-way -> cold subprocess finishes custom, track, recurring, platform & ledger."""
    data_dir = tmp_path / f"clear_{failpoint}"

    setup = _run_py(
        data_dir,
        """
        import json, auth, project_store, recurring_todo_store, user_paths
        from platform_state import PlatformStateStore
        from services import workspace as ws
        from storage import write_json_file
        ok, err = auth.register("alice", "pw123456")
        assert ok, err
        c1, _ = ws.create_custom_record("alice", {"text": "已完成1"}, actor="web")
        c2, _ = ws.create_custom_record("alice", {"text": "已完成2"}, actor="web")
        ws.update_custom_record("alice", c1["id"], {"done": True}, actor="web")
        ws.update_custom_record("alice", c2["id"], {"done": True}, actor="web")
        tr = project_store.create_track("alice", {"name": "主线"}, actor="web")
        st = project_store.create_task("alice", tr["id"], {"name": "已完成步骤", "done": True}, actor="web")
        rec = recurring_todo_store.create_series("alice", {
            "title": "周报", "first_due_date": "2026-12-29", "interval_weeks": 1,
        }, actor="web")
        recurring_todo_store.complete_occurrence("alice", rec["id"], "2026-12-29", True, actor="web")
        u_dir = user_paths.user_dir("alice")
        write_json_file(u_dir / "haoke_cache.json", {
            "items": [{"id": 501, "title": "好课作业", "course": "软件工程", "remote_status": "pending"}]
        })
        store = PlatformStateStore(lambda u: user_paths.user_dir(u) / "haoke_state.json", int, cache_filename="haoke_cache.json")
        store.update("alice", "complete", 501, actor="web")
        p_bytes = (u_dir / "projects.json").read_text(encoding="utf-8")
        print(json.dumps({"c1": c1["id"], "c2": c2["id"], "step": st["id"], "p_bytes": p_bytes}))
        """,
    )
    assert setup.returncode == 0, setup.stderr
    meta = json.loads(setup.stdout.strip().splitlines()[-1])

    crash = _run_py(
        data_dir,
        f"""
        import os, tx_wal
        from services import workspace as ws
        def hook(point, ctx):
            if point == {failpoint!r} and ctx.get("op_type") == "clear_completed_todos":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        ws.clear_completed_todos("alice", actor="web")
        """,
    )
    assert crash.returncode == 137, crash.stderr

    recover = _run_py(
        data_dir,
        """
        import json, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        todos = read_json_file(u_dir / "custom_todos.json", [])
        rec = read_json_file(u_dir / "recurring_todos.json", {})
        hk = read_json_file(u_dir / "haoke_state.json", {})
        ledger = read_json_file(u_dir / "agent_changes.json", {})
        del_ids = sorted(e["entity_id"] for e in ledger.get("events", []) if e.get("entity_type") == "custom_todo" and e.get("action") == "deleted")
        print(json.dumps({
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "todo_ids": [t["id"] for t in todos],
            "step_archived": bool(todos[0].get("completed_archived")) if todos else False,
            "rec_archived": bool(rec["series"][0]["occurrences"]["2026-12-29"].get("completed_archived")),
            "hk_archived": hk.get("completed_archived", []),
            "del_ids": del_ids,
            "p_bytes": (u_dir / "projects.json").read_text(encoding="utf-8"),
        }))
        """,
    )
    assert recover.returncode == 0, recover.stderr
    res = json.loads(recover.stdout.strip().splitlines()[-1])
    assert res["wal_exists"] is False
    assert res["todo_ids"] == [meta["step"]]
    assert res["step_archived"] is True
    assert res["rec_archived"] is True
    assert res["hk_archived"] == [501]
    assert res["del_ids"] == sorted([f"custom:{meta['c1']}", f"custom:{meta['c2']}"])
    assert res["p_bytes"] == meta["p_bytes"]


@pytest.mark.parametrize("point", ["before_wal_write", "after_wal_write", "after_primary_write", "before_ledger_write"])
def test_sync_publication_cold_restart_includes_cache(tmp_path, point):
    """Crash the real cache callback path, including the window before WAL persistence."""
    process = _run_py(tmp_path, f"""
        import os, auth, platform_sync, tx_wal, user_paths
        from storage import write_json_file
        from sync_credibility import SyncOutcome
        assert auth.register("alice", "password123")[0]
        path = user_paths.user_dir("alice") / "haoke_cache.json"
        write_json_file(path, [{{"id": 1, "title": "old"}}])
        platform_sync.record_result("alice", "haoke", ok=True, has_cache=True, attempt_seq=1)
        def crash(point, ctx):
            if point == {point!r} and ctx["op_type"] == "platform_sync_publish":
                os._exit(137)
        with tx_wal.failpoint_hook(crash):
            platform_sync.commit_sync_writeback(
                "alice", "haoke", attempt_seq=2, attempt_started_at=None,
                outcome=SyncOutcome("haoke", "partial_success", unconfirmed_scopes=["B"]),
                write_cache_fn=lambda: write_json_file(path, [{{"id": 2, "title": "new"}}]),
            )
    """)
    assert process.returncode == 137, process.stderr
    cold = _run_py(tmp_path, """
        import json, platform_sync, agent_ledger, user_paths
        from storage import read_json_file
        folder = user_paths.user_dir("alice")
        cache = read_json_file(folder / "haoke_cache.json", [])
        status = platform_sync.get("alice", "haoke")
        events = read_json_file(folder / "agent_changes.json", {})["events"]
        print(json.dumps([cache[0]["id"], status["last_attempt_seq"], status["sync_state"],
                          [e["type"] for e in events], (folder / ".tx_wal.json").exists()]))
    """)
    assert cold.returncode == 0, cold.stderr
    expected = ([1, 1, "complete_success", [], False] if point == "before_wal_write" else
                [2, 2, "partial_success", ["platform_offline"], False])
    assert json.loads(cold.stdout) == expected


def test_subprocess_hard_exit_platform_state_sync_and_clear_platform_data(tmp_path):
    """Hard-kill platform_state.update_and_track, platform_sync.record_sync_outcome, and clear_platform_data."""
    data_dir = tmp_path / "platform_crashes"

    # Setup account + initial haoke cache
    setup = _run_py(
        data_dir,
        """
        import auth, user_paths
        from storage import write_json_file
        ok, err = auth.register("alice", "pw123456")
        assert ok, err
        u_dir = user_paths.user_dir("alice")
        write_json_file(u_dir / "haoke_cache.json", {
            "items": [{"id": 801, "title": "体系结构实验", "course": "计算机体系结构", "remote_status": "pending"}]
        })
        """,
    )
    assert setup.returncode == 0, setup.stderr

    # 1) platform_state.update_and_track crash at after_primary_write -> cold recovery writes 2 coalesced ledger events
    c_state = _run_py(
        data_dir,
        """
        import os, tx_wal, user_paths
        from platform_state import PlatformStateStore
        store = PlatformStateStore(lambda u: user_paths.user_dir(u) / "haoke_state.json", int, cache_filename="haoke_cache.json")
        def hook(point, ctx):
            if point == "after_primary_write" and ctx.get("op_type") == "platform_state_mutation":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        store.update_and_track("alice", 801, completed=True, tracking_state="someday", actor="web")
        """,
    )
    assert c_state.returncode == 137, c_state.stderr

    r_state = _run_py(
        data_dir,
        """
        import json, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        st = read_json_file(u_dir / "haoke_state.json", {})
        ledger = read_json_file(u_dir / "agent_changes.json", {})
        types = [e.get("type") for e in ledger.get("events", [])]
        print(json.dumps({
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "completed": st.get("completed", []),
            "tracking": st.get("tracking", {}),
            "types": types,
        }))
        """,
    )
    assert r_state.returncode == 0, r_state.stderr
    out_state = json.loads(r_state.stdout.strip().splitlines()[-1])
    assert out_state["wal_exists"] is False
    assert out_state["completed"] == [801]
    assert out_state["tracking"]["801"]["tracking_state"] == "someday"
    assert "assignment_completed" in out_state["types"]
    assert "platform_assignment_tracking_updated" in out_state["types"]

    # 2) platform_sync.record_sync_outcome crash at after_primary_write -> cold recovery writes snapshot + added event
    seed_sync_baseline = _run_py(
        data_dir,
        """
        import platform_sync, sync_credibility, user_paths
        from storage import write_json_file
        # First complete sync establishes baseline snapshot for haoke
        outcome1 = sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="complete_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=1,
            confirmed_scopes=[sync_credibility.SyncScope("c1", "计算机体系结构").to_dict()],
            item_counts={"total": 1, "added": 1, "retained": 0, "preserved_unconfirmed": 0},
        )
        seq1, started1 = platform_sync.begin_sync_attempt()
        platform_sync.record_sync_outcome("alice", "haoke", outcome1, attempt_seq=seq1, attempt_started_at=started1)
        # Second sync brings a brand-new assignment 802
        write_json_file(user_paths.user_dir("alice") / "haoke_cache.json", {
            "items": [
                {"id": 801, "title": "体系结构实验", "course": "计算机体系结构", "remote_status": "pending"},
                {"id": 802, "title": "体系结构新作业", "course": "计算机体系结构", "remote_status": "pending"},
            ]
        })
        """,
    )
    assert seed_sync_baseline.returncode == 0, seed_sync_baseline.stderr

    c_sync = _run_py(
        data_dir,
        """
        import os, platform_sync, sync_credibility, tx_wal
        outcome = sync_credibility.SyncOutcome(
            platform="haoke",
            sync_state="complete_success",
            has_cache=True,
            directory_confirmed=True,
            expected_scope_count=1,
            confirmed_scopes=[sync_credibility.SyncScope("c1", "计算机体系结构").to_dict()],
            item_counts={"total": 2, "added": 1, "retained": 1, "preserved_unconfirmed": 0},
        )
        seq, started = platform_sync.begin_sync_attempt()
        def hook(point, ctx):
            if point == "after_primary_write" and ctx.get("op_type") == "platform_sync_publish":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        platform_sync.record_sync_outcome("alice", "haoke", outcome, attempt_seq=seq, attempt_started_at=started)
        """,
    )
    assert c_sync.returncode == 137, c_sync.stderr

    r_sync = _run_py(
        data_dir,
        """
        import json, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        sync_doc = read_json_file(u_dir / "platform_sync_status.json", {})
        snaps = read_json_file(u_dir / "agent_snapshots.json", {})
        ledger = read_json_file(u_dir / "agent_changes.json", {})
        added = [e for e in ledger.get("events", []) if e.get("type") == "assignment_added" and e.get("source") == "haoke"]
        haoke_items = (snaps.get("haoke") or {}).get("items") or {}
        print(json.dumps({
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "sync_state": sync_doc["platforms"]["haoke"]["sync_state"],
            "has_snap": "haoke:802" in haoke_items,
            "added_count": len(added),
        }))
        """,
    )
    assert r_sync.returncode == 0, r_sync.stderr
    out_sync = json.loads(r_sync.stdout.strip().splitlines()[-1])
    assert out_sync == {"wal_exists": False, "sync_state": "complete_success", "has_snap": True, "added_count": 1}

    # 3) app.py clear_platform_data (DELETE /api/platform/haoke/data) crash at after_primary_write -> cold recovery
    seed_clear = _run_py(
        data_dir,
        """
        import external_subtasks, user_paths
        from storage import write_json_file
        u_dir = user_paths.user_dir("alice")
        write_json_file(u_dir / "config.json", {"haoke_connection_revision": 2})
        external_subtasks.save_subtasks("alice", "haoke", "801", [{"id": 1, "text": "子步骤", "done": False}])
        """,
    )
    assert seed_clear.returncode == 0, seed_clear.stderr

    c_clear = _run_py(
        data_dir,
        """
        import os, app as dashboard, tx_wal
        dashboard.app.config.update(TESTING=True)
        client = dashboard.app.test_client()
        with client.session_transaction() as sess:
            sess.update(username="alice", _csrf_token="csrf")
        def hook(point, ctx):
            if point == "after_primary_write" and ctx.get("op_type") == "clear_platform_data":
                os._exit(137)
        tx_wal.set_failpoint_hook(hook)
        client.delete("/api/platform/haoke/data", headers={"X-CSRF-Token": "csrf"})
        """,
    )
    assert c_clear.returncode == 137, c_clear.stderr

    r_clear = _run_py(
        data_dir,
        """
        import json, external_subtasks, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        cfg = read_json_file(u_dir / "config.json", {})
        sync_doc = read_json_file(u_dir / "platform_sync_status.json", {})
        snaps = read_json_file(u_dir / "agent_snapshots.json", {})
        print(json.dumps({
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "cache_exists": (u_dir / "haoke_cache.json").exists(),
            "state_exists": (u_dir / "haoke_state.json").exists(),
            "rev": cfg.get("haoke_connection_revision"),
            "subtasks": external_subtasks.load_subtasks("alice", "haoke", "801"),
            "conn": sync_doc["platforms"]["haoke"]["connection_state"],
            "has_snap": "haoke" in snaps,
        }))
        """,
    )
    assert r_clear.returncode == 0, r_clear.stderr
    out_clear = json.loads(r_clear.stdout.strip().splitlines()[-1])
    assert out_clear == {
        "wal_exists": False,
        "cache_exists": False,
        "state_exists": False,
        "rev": 3,
        "subtasks": [],
        "conn": "unconfigured",
        "has_snap": False,
    }


# =====================================================================
# 2. 100x Repeated Recovery Across Real Domain Ops (0 Duplicates)
# =====================================================================


def test_100x_repeated_recovery_real_domain_ops_zero_duplicates_never_overwrites_newer(workspace):
    """Replaying pending WAL 100x for create/update/delete/cascade/sync/preferences produces 0 dupes
    and never overwrites newer edits."""
    client, headers = workspace
    wal_path = tx_wal.wal_path_for("alice")
    u_dir = user_paths.user_dir("alice")

    # A) custom_todo_create
    hook, st = _crash_once_at("after_wal_write", op_type="custom_todo_create")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.create_custom_record("alice", {"text": "幂等新建"}, actor="web")
    assert st["fired"]
    create_wal = wal_path.read_bytes()
    _replay_wal_100x("alice", create_wal)
    todos = _read_todos("alice")
    assert len(todos) == 1
    todo_id = todos[0]["id"]
    assert len([e for e in _ledger_events("alice") if e.get("action") == "created" and e.get("entity_type") == "custom_todo"]) == 1

    # B) custom_todo_update + newer edit protection
    hook, st = _crash_once_at("after_primary_write", op_type="custom_todo_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.update_custom_record("alice", todo_id, {"text": "过期修改"}, actor="web")
    assert st["fired"]
    upd_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    workspace_svc.update_custom_record("alice", todo_id, {"text": "最新修改"}, actor="web")
    ev_before = len(_ledger_events("alice"))
    _replay_wal_100x("alice", upd_wal)
    assert next(t for t in _read_todos("alice") if t["id"] == todo_id)["text"] == "最新修改"
    assert len(_ledger_events("alice")) == ev_before

    # C) custom_todo_delete on completed track step (with progress floor)
    tr = project_store.create_track("alice", {"name": "地板主线"}, actor="web")
    step = project_store.create_task("alice", tr["id"], {"name": "已完成步骤", "done": True}, actor="web")
    hook, st = _crash_once_at("after_primary_write", op_type="custom_todo_delete")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.delete_custom_record("alice", step["id"], actor="web")
    assert st["fired"]
    del_wal = wal_path.read_bytes()
    _replay_wal_100x("alice", del_wal)
    assert len([e for e in _ledger_events("alice") if e.get("action") == "deleted" and e.get("entity_id") == f"custom:{step['id']}"]) == 1
    assert project_store.get_track("alice", tr["id"])["last_progress_at"] == step["completed_at"]

    # D) tag_delete cascade
    tag = tag_store.create_tag("alice", "幂等标签", color="blue", actor="web")
    workspace_svc.update_custom_record("alice", todo_id, {"tag_id": tag["id"]}, actor="web")
    hook, st = _crash_once_at("after_primary_write", op_type="tag_delete")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            tag_store.delete_tag("alice", tag["id"], actor="web")
    assert st["fired"]
    tag_del_wal = wal_path.read_bytes()
    _replay_wal_100x("alice", tag_del_wal)
    assert next(t for t in _read_todos("alice") if t["id"] == todo_id)["tag_id"] is None
    assert len([e for e in _ledger_events("alice") if e.get("entity_type") == "tag" and e.get("action") == "deleted"]) == 1

    # E) platform_sync.record_sync_outcome (establish baseline snapshot, then add item 911 & replay 100x)
    write_json_file(u_dir / "haoke_cache.json", {
        "items": [{"id": 910, "title": "离散数学作业", "course": "离散数学", "remote_status": "pending"}]
    })
    base_outcome = sync_credibility.SyncOutcome(
        platform="haoke",
        sync_state="complete_success",
        has_cache=True,
        directory_confirmed=True,
        expected_scope_count=1,
        confirmed_scopes=[sync_credibility.SyncScope("c1", "离散数学").to_dict()],
        item_counts={"total": 1, "added": 1, "retained": 0, "preserved_unconfirmed": 0},
    )
    seq0, started0 = platform_sync.begin_sync_attempt()
    platform_sync.record_sync_outcome("alice", "haoke", base_outcome, attempt_seq=seq0, attempt_started_at=started0)

    write_json_file(u_dir / "haoke_cache.json", {
        "items": [
            {"id": 910, "title": "离散数学作业", "course": "离散数学", "remote_status": "pending"},
            {"id": 911, "title": "离散数学新增作业", "course": "离散数学", "remote_status": "pending"},
        ]
    })
    outcome = sync_credibility.SyncOutcome(
        platform="haoke",
        sync_state="complete_success",
        has_cache=True,
        directory_confirmed=True,
        expected_scope_count=1,
        confirmed_scopes=[sync_credibility.SyncScope("c1", "离散数学").to_dict()],
        item_counts={"total": 2, "added": 1, "retained": 1, "preserved_unconfirmed": 0},
    )
    seq, started = platform_sync.begin_sync_attempt()
    hook, st = _crash_once_at("after_primary_write", op_type="platform_sync_publish")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            platform_sync.record_sync_outcome("alice", "haoke", outcome, attempt_seq=seq, attempt_started_at=started)
    assert st["fired"]
    sync_wal = wal_path.read_bytes()
    _replay_wal_100x("alice", sync_wal)
    added_ev = [e for e in _ledger_events("alice") if e.get("type") == "assignment_added" and e.get("source") == "haoke"]
    assert len(added_ev) == 1

    # F) agent_preferences_update (single version bump + never overwrites newer prefs)
    hook, st = _crash_once_at("after_primary_write", op_type="agent_preferences_update")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            client.put("/api/agent/settings-v2", headers=headers, json={"habit": "旧习惯"})
    assert st["fired"]
    pref_wal = wal_path.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True
    assert _ledger_doc("alice")["preferences_version"] == 1
    assert client.put("/api/agent/settings-v2", headers=headers, json={"habit": "新习惯"}).status_code == 200
    assert _ledger_doc("alice")["preferences_version"] == 2
    _replay_wal_100x("alice", pref_wal)
    assert _ledger_doc("alice")["preferences_version"] == 2
    assert read_json_file(u_dir / "agent_preferences.json", {})["habit"] == "新习惯"


# =====================================================================
# 3. Disk Write Failures (ENOSPC / PermissionError) + Corruption Fail-Closed
# =====================================================================


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: OSError(errno.ENOSPC, "No space left on device"),
        lambda: PermissionError(errno.EACCES, "Access denied"),
    ],
    ids=["ENOSPC", "PermissionError"],
)
def test_disk_write_failures_every_stage_and_clean_recovery(workspace, monkeypatch, exc_factory):
    """Verify ENOSPC / PermissionError at WAL, primary, secondary, and ledger write stages."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Disk", mode="full_collaborate")["token"]
    u_dir = user_paths.user_dir("alice")
    wal_path = tx_wal.wal_path_for("alice")
    real_write = storage._atomic_write_bytes

    def fail_on(target_filename: str):
        def wrapped(path, payload, *, fsync=False):
            if Path(path).name == target_filename:
                raise exc_factory()
            return real_write(path, payload, fsync=fsync)
        return wrapped

    # Stage A: WAL write fails -> primary untouched, no WAL left, error raised
    with monkeypatch.context() as mp:
        hook_fn = fail_on(".tx_wal.json")
        mp.setattr(storage, "_atomic_write_bytes", hook_fn)
        mp.setattr(tx_wal, "_atomic_write_bytes", hook_fn)
        with pytest.raises((OSError, PermissionError)):
            workspace_svc.create_custom_record("alice", {"text": "WAL磁盘满"}, actor="web")
    assert not wal_path.exists()
    assert _read_todos("alice") == []

    # Stage B: Primary write fails -> WAL rolled back cleanly, primary untouched
    with monkeypatch.context() as mp:
        mp.setattr(storage, "_atomic_write_bytes", fail_on("custom_todos.json"))
        with pytest.raises((OSError, PermissionError)):
            workspace_svc.create_custom_record("alice", {"text": "主文件磁盘满"}, actor="web")
    assert not wal_path.exists()
    assert _read_todos("alice") == []

    # Seed tag + todo for Stage C (secondary failure)
    tag = tag_store.create_tag("alice", "磁盘故障标签", color="amber", actor="web")
    todo, _ = workspace_svc.create_custom_record("alice", {"text": "带标签任务", "tag_id": tag["id"]}, actor="web")

    # Stage C: Secondary write fails (custom_todos.json during tag_delete) -> WAL retained -> heals on disk recovery
    with monkeypatch.context() as mp:
        mp.setattr(storage, "_atomic_write_bytes", fail_on("custom_todos.json"))
        with pytest.raises((OSError, PermissionError)):
            tag_store.delete_tag("alice", tag["id"], actor="web")
    assert wal_path.exists()
    wal_doc = json.loads(wal_path.read_text(encoding="utf-8"))
    assert wal_doc["steps"]["primary"] == "done"
    assert wal_doc["steps"]["secondary"] == "failed"

    # Once disk fault clears, next read heals secondary + ledger & deletes WAL!
    healed_todos = _read_todos("alice")
    assert not wal_path.exists()
    assert next(t for t in healed_todos if t["id"] == todo["id"])["tag_id"] is None
    assert len([e for e in _ledger_events("alice") if e.get("entity_type") == "tag" and e.get("action") == "deleted"]) == 1

    # Stage D: Ledger write fails (agent_changes.json) -> WAL retained, resync_required=True -> heals on recovery
    cursor_before = tool(client, token, "get_overview").get_json()["cursor"]
    with monkeypatch.context() as mp:
        mp.setattr(storage, "_atomic_write_bytes", fail_on("agent_changes.json"))
        resp = client.put(f"/api/custom/todos/{todo['id']}", headers=headers, json={"text": "账本磁盘满"})
        assert resp.status_code == 503
        assert resp.get_json()["code"] == "ledger_write_failed"
        assert wal_path.exists()
        # While disk fault is still active, agent_ledger.changes() forces resync_required=True!
        poll_during = tool(client, token, "list_changes", {"cursor": cursor_before}).get_json()
        assert poll_during.get("resync_required") is True

    # Once disk recovers, next poll heals WAL & still demands resync for pre-fault cursor
    poll_after = tool(client, token, "list_changes", {"cursor": cursor_before}).get_json()
    assert poll_after.get("resync_required") is True
    assert not wal_path.exists()
    assert not (u_dir / "agent_ledger_resync.json").exists()
    assert next(t for t in _read_todos("alice") if t["id"] == todo["id"])["text"] == "账本磁盘满"


def test_corrupt_wal_ledger_and_resync_marker_fail_closed_preserve_evidence(workspace):
    """Corrupt WAL, corrupt agent_changes.json, and corrupt agent_ledger_resync.json fail closed with evidence."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Corrupt", mode="full_collaborate")["token"]
    u_dir = user_paths.user_dir("alice")
    wal_path = tx_wal.wal_path_for("alice")

    # 1) Corrupt WAL (truncated JSON) -> fail closed + .tx_wal.json.corrupt-* preserved
    wal_path.write_bytes(b'{"wal_version": 1, "tx_id": "tx_bad"')
    with pytest.raises(JsonFileCorruptionError):
        _read_todos("alice")
    assert any(p.name.startswith(".tx_wal.json.corrupt-") for p in u_dir.iterdir())
    assert client.post("/api/custom/todos", headers=headers, json={"text": "应被拒绝"}).status_code == 503

    # 2) Tampered WAL checksum -> fail closed + .corrupt-* preserved
    valid_wal = {
        "wal_version": 1,
        "tx_id": "tx_tampered",
        "username": "alice",
        "account_id": auth.session_identity("alice")[0],
        "session_version": 1,
        "op_type": "custom_todo_create",
        "status": "prepared",
        "created_at": "2026-12-29T00:00:00+00:00",
        "updated_at": "2026-12-29T00:00:00+00:00",
        "expected_version": None,
        "payload": {"todo": {"id": 999, "text": "恶意注入"}},
        "ledger_events": [],
        "recovery_info": {},
        "steps": {"primary": "pending", "secondary": "skipped", "ledger": "skipped"},
        "checksum": "0" * 64,
    }
    wal_path.write_text(json.dumps(valid_wal), encoding="utf-8")
    with pytest.raises(JsonFileCorruptionError):
        tx_wal.recover_pending_tx("alice")
    wal_path.unlink()

    # 3) Corrupt agent_changes.json -> fail closed (503) + .corrupt-* preserved
    ledger_path = u_dir / "agent_changes.json"
    ledger_path.write_bytes(b"{corrupt_ledger")
    assert client.post("/api/custom/todos", headers=headers, json={"text": "账本损坏"}).status_code == 503
    assert any(p.name.startswith("agent_changes.json.corrupt-") for p in u_dir.iterdir())
    ledger_path.unlink()

    # 4) Corrupt agent_ledger_resync.json -> fail closed (503) and original corrupt bytes preserved untouched
    resync_path = u_dir / "agent_ledger_resync.json"
    bad_bytes = b'{"epoch": 12345}'
    resync_path.write_bytes(bad_bytes)
    assert client.post("/api/custom/todos", headers=headers, json={"text": "标记损坏"}).status_code == 503
    assert tool(client, token, "list_changes", {"cursor": "initial:0"}).status_code == 503
    assert resync_path.read_bytes() == bad_bytes


# =====================================================================
# 4. Concurrent Edits: Multi-Thread & Multi-Process (0 Lost Updates)
# =====================================================================


def test_multithread_concurrent_edits_across_all_domains_zero_lost_updates(workspace):
    """12 threads concurrently mutating custom todos, track steps, tags, recurring, schedule,
    and platform state on one account lose 0 updates and match exact ledger event counts."""
    u_dir = user_paths.user_dir("alice")
    today_iso = datetime.now(SHANGHAI_TZ).date().isoformat()

    tr = project_store.create_track("alice", {"name": "多线程主线"}, actor="web")
    steps = [project_store.create_task("alice", tr["id"], {"name": f"步骤{i}"}, actor="web") for i in range(4)]
    rec = recurring_todo_store.create_series("alice", {
        "title": "并发重复", "first_due_date": today_iso, "interval_weeks": 1,
    }, actor="web")
    write_json_file(u_dir / "haoke_cache.json", {
        "items": [
            {"id": 600 + i, "title": f"好课{i}", "course": "数据结构", "remote_status": "pending"}
            for i in range(4)
        ]
    })
    store = PlatformStateStore(lambda u: user_paths.user_dir(u) / "haoke_state.json", int, cache_filename="haoke_cache.json")

    baseline_events = len(_ledger_events("alice"))

    def worker(idx: int):
        if idx < 4:
            project_store.update_task("alice", tr["id"], steps[idx]["id"], {"done": True}, actor="web")
        elif idx < 8:
            workspace_svc.create_custom_record("alice", {"text": f"并发待办-{idx}"}, actor="web")
        elif idx < 11:
            tag_store.create_tag("alice", f"并发标签-{idx}", actor="web")
        elif idx < 14:
            schedule_store.create_item(
                "alice",
                "one_off",
                {"title": f"并发日程-{idx}", "date": today_iso, "start_time": f"{10 + (idx - 11):02d}:00", "end_time": f"{10 + (idx - 11):02d}:30", "location": "B1"},
                actor="web",
            )
        elif idx == 14:
            recurring_todo_store.complete_occurrence("alice", rec["id"], today_iso, True, actor="web")
        else:
            store.update_and_track("alice", 600 + (idx - 15), completed=True, tracking_state="someday", actor="web")

    # Total ops: 4 steps + 4 custom + 3 tags + 3 schedule + 1 recurring + 4 platform (2 events each) = 19 ops, 23 events!
    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(worker, i) for i in range(19)]
        for f in futs:
            f.result(timeout=45)

    assert not tx_wal.wal_path_for("alice").exists()
    assert project_store.get_track("alice", tr["id"])["completed_count"] == 4
    assert len([t for t in _read_todos("alice") if t.get("text", "").startswith("并发待办-")]) == 4
    assert len(tag_store.load_tags("alice")) == 3
    assert len(schedule_store.load_items("alice")["one_off"]) == 3
    assert recurring_todo_store.load_store("alice")["series"][0]["occurrences"][today_iso]["status"] == "completed"
    hk_state = store.load("alice")
    assert set(hk_state["completed"]) == {600, 601, 602, 603}
    assert len(_ledger_events("alice")) == baseline_events + 23


def test_multiprocess_concurrent_writes_shared_data_dir_zero_lost_updates(tmp_path):
    """4 concurrent OS subprocesses sharing temp CANVAS_DASHBOARD_DATA_DIR lose 0 updates and 0 ledger events."""
    data_dir = tmp_path / "mp_data"

    setup = _run_py(
        data_dir,
        """
        import json, auth, project_store, user_paths
        from storage import read_json_file
        ok, err = auth.register("alice", "pw123456")
        assert ok, err
        tr = project_store.create_track("alice", {"name": "多进程主线"}, actor="web")
        step_ids = [
            project_store.create_task("alice", tr["id"], {"name": f"步骤{i}"}, actor="web")["id"]
            for i in range(8)
        ]
        ev_cnt = len(read_json_file(user_paths.user_dir("alice") / "agent_changes.json", {}).get("events", []))
        print(json.dumps({"track_id": tr["id"], "step_ids": step_ids, "baseline_events": ev_cnt}))
        """,
    )
    assert setup.returncode == 0, setup.stderr
    meta = json.loads(setup.stdout.strip().splitlines()[-1])

    env = {
        **os.environ,
        "CANVAS_DASHBOARD_DATA_DIR": str(data_dir),
        "PYTHONPATH": str(REPO_ROOT),
    }

    procs = []
    for wid in range(4):
        s_a, s_b = meta["step_ids"][wid * 2], meta["step_ids"][wid * 2 + 1]
        worker_code = textwrap.dedent(
            f"""
            import project_store
            from services import workspace as ws
            for j in range(5):
                ws.create_custom_record("alice", {{"text": "MP-w{wid}-" + str(j)}}, actor="web")
            project_store.update_task("alice", {meta['track_id']}, {s_a}, {{"done": True}}, actor="web")
            project_store.update_task("alice", {meta['track_id']}, {s_b}, {{"done": True}}, actor="web")
            """
        )
        procs.append(subprocess.Popen([sys.executable, "-c", worker_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))

    for wid, proc in enumerate(procs):
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, f"worker {wid} failed (rc={proc.returncode}): {err}"

    verify = _run_py(
        data_dir,
        f"""
        import json, project_store, user_paths
        from storage import read_json_file
        u_dir = user_paths.user_dir("alice")
        todos = read_json_file(u_dir / "custom_todos.json", [])
        mp_todos = [t for t in todos if t.get("text", "").startswith("MP-w")]
        tr = project_store.get_track("alice", {meta['track_id']})
        ledger = read_json_file(u_dir / "agent_changes.json", {{}})
        print(json.dumps({{
            "wal_exists": (u_dir / ".tx_wal.json").exists(),
            "mp_todo_count": len(mp_todos),
            "unique_ids": len({{t["id"] for t in todos}}),
            "total_todos": len(todos),
            "track_completed": tr["completed_count"],
            "event_delta": len(ledger.get("events", [])) - {meta['baseline_events']},
        }}))
        """,
    )
    assert verify.returncode == 0, verify.stderr
    res = json.loads(verify.stdout.strip().splitlines()[-1])
    assert res == {
        "wal_exists": False,
        "mp_todo_count": 20,
        "unique_ids": 28,
        "total_todos": 28,
        "track_completed": 8,
        "event_delta": 28,
    }


# =====================================================================
# 5. Cross-Account Isolation (0 Cross-Account Mis-Recovery)
# =====================================================================


def test_cross_account_isolation_crash_corruption_and_reused_username(workspace):
    """Account A crash, corrupt WAL, or deleted+re-created username NEVER affects Account B or mis-recovers."""
    ok, err = auth.register("bob", "bobpass123")
    assert ok, err
    bob_tok = agent_auth.create_token("bob", name="BobPA", tier="full_collaborate")

    # Scenario A: alice crashes mid-WAL -> bob reads/writes freely without touching alice's WAL
    tag_a = tag_store.create_tag("alice", "AliceTag", actor="web")
    hook, st = _crash_once_at("after_primary_write", op_type="tag_delete")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            tag_store.delete_tag("alice", tag_a["id"], actor="web")
    assert st["fired"]
    alice_wal = tx_wal.wal_path_for("alice")
    assert alice_wal.exists()

    bob_todo, _ = workspace_svc.create_custom_record("bob", {"text": "Bob正常待办"}, actor="web")
    assert bob_todo["text"] == "Bob正常待办"
    assert alice_wal.exists()  # Bob NEVER touched Alice's pending WAL!
    assert tx_wal.recover_pending_tx("alice") is True
    assert not alice_wal.exists()

    # Scenario B: alice has corrupt WAL -> alice fails closed, bob reads/writes & resolves Bearer token cleanly
    alice_wal.write_bytes(b"{corrupt_alice_wal")
    with pytest.raises(JsonFileCorruptionError):
        _read_todos("alice")
    resolved = agent_auth.resolve_token(bob_tok)
    assert resolved is not None and resolved["username"] == "bob"
    bob_todo2, _ = workspace_svc.create_custom_record("bob", {"text": "Bob不受影响"}, actor="web")
    assert len(_read_todos("bob")) == 2
    alice_wal.unlink()

    # Scenario C: alice crashes mid-WAL -> alice deleted & re-registered with SAME username (new account_id)
    old_account_id = auth.session_identity("alice")[0]
    hook, st = _crash_once_at("after_wal_write", op_type="custom_todo_create")
    with tx_wal.failpoint_hook(hook):
        with pytest.raises(tx_wal.SimulatedCrashError):
            workspace_svc.create_custom_record("alice", {"text": "旧账户残留待办"}, actor="web")
    assert st["fired"]
    stale_old_alice_wal = alice_wal.read_bytes()
    assert tx_wal.recover_pending_tx("alice") is True

    # Delete alice and re-register a brand-new alice with a brand-new account_id
    ok_del, err_del = auth.delete_account("alice", "password1", "永久删除")
    assert ok_del, err_del
    ok_reg, err_reg = auth.register("alice", "newpass123")
    assert ok_reg, err_reg
    new_account_id = auth.session_identity("alice")[0]
    assert new_account_id != old_account_id

    # Plant old alice's WAL in new alice's directory -> MUST fail closed & preserve .corrupt-* (0 mis-recovery!)
    new_alice_dir = user_paths.user_dir("alice")
    new_alice_dir.mkdir(parents=True, exist_ok=True)
    tx_wal.wal_path_for("alice").write_bytes(stale_old_alice_wal)
    with pytest.raises(JsonFileCorruptionError):
        _read_todos("alice")
    assert any(p.name.startswith(".tx_wal.json.corrupt-") for p in new_alice_dir.iterdir())
    # Clean corrupt WAL and verify old todo was NEVER written into new alice!
    tx_wal.wal_path_for("alice").unlink()
    assert _read_todos("alice") == []


# =====================================================================
# 6. Legacy JSON & Legacy HTTP API Backward Compatibility
# =====================================================================


def test_legacy_json_and_legacy_http_api_backward_compatibility(workspace):
    """Pre-WAL legacy v3 projects, legacy custom_todos, legacy embedded snapshots, and legacy
    platform_sync_status migrate and work cleanly through legacy HTTP & Agent APIs."""
    client, headers = workspace
    token = issue(client, headers, name="PA-Legacy", mode="full_collaborate")["token"]
    u_dir = user_paths.user_dir("alice")

    # 1) Legacy v3 projects.json (with embedded tasks, no v4 tracks)
    write_json_file(u_dir / "projects.json", {
        "version": 3,
        "next_project_id": 2,
        "projects": [
            {
                "id": 1,
                "name": "旧版科研项目",
                "objective": "验证向后兼容",
                "status": "active",
                "sort_order": 0,
                "created_at": "2026-10-01T10:00:00+08:00",
                "updated_at": "2026-10-01T10:00:00+08:00",
                "tasks": [
                    {"id": 1, "name": "旧已完成步骤", "done": True, "created_at": "2026-10-02T10:00:00+08:00"},
                    {"id": 2, "name": "旧未完成步骤", "done": False, "created_at": "2026-10-03T10:00:00+08:00"},
                ],
            }
        ],
    })
    # 2) Legacy custom_todos.json (minimal pre-R2 fields)
    write_json_file(u_dir / "custom_todos.json", [
        {"id": 10, "text": "旧版待办", "done": False, "created_at": "2026-10-01T08:00:00+08:00"}
    ])
    # 3) Legacy agent_changes.json (no applied_tx_ids, WITH embedded snapshots)
    write_json_file(u_dir / "agent_changes.json", {
        "version": 2,
        "epoch": "legacy-epoch-1",
        "sequence": 1,
        "preferences_version": 0,
        "events": [{"seq": 1, "type": "custom_todo_created", "at": "2026-10-01T08:00:00Z"}],
        "snapshots": {"haoke": {"1": {"id": 1, "title": "旧好课作业", "due_ts": None}}},
        "health": {},
        "stamps": {},
    })
    # 4) Legacy platform_sync_status.json (no R3 sync_state/scopes/attempt_seq keys)
    write_json_file(u_dir / "platform_sync_status.json", {
        "version": 1,
        "platforms": {
            "haoke": {
                "version": 1,
                "connection_state": "connected",
                "data_state": "fresh",
                "connected_at": "2026-10-01T08:00:00+08:00",
                "last_attempt_at": "2026-12-29T10:00:00+08:00",
                "last_success_at": "2026-12-29T10:00:00+08:00",
                "consecutive_failures": 0,
                "error_code": None,
                "error_message": None,
                "calendar_eligible": True,
            }
        },
    })
    assert not tx_wal.wal_path_for("alice").exists()

    # Exercise legacy HTTP endpoints
    proj_resp = client.get("/api/projects")
    assert proj_resp.status_code == 200
    assert (u_dir / "projects.json.v3.bak").exists()
    projects = proj_resp.get_json()["projects"]
    assert len(projects) == 1 and projects[0]["completed_count"] == 1 and projects[0]["pending_count"] == 1

    # Complete legacy step 2 via legacy /api/projects/1/tasks/2 route -> triggers WAL + safe legacy snapshot split!
    step_put = client.put("/api/projects/1/tasks/2", headers=headers, json={"done": True})
    assert step_put.status_code == 200
    assert step_put.get_json()["task"]["done"] is True

    # Legacy custom todos GET/POST/PUT
    todos_get = client.get("/api/custom/todos")
    assert todos_get.status_code == 200
    assert any(t["text"] == "旧版待办" for t in todos_get.get_json()["data"])
    assert client.put("/api/custom/todos/10", headers=headers, json={"text": "旧版待办已更新"}).status_code == 200

    # Verify legacy embedded snapshots migrated cleanly to agent_snapshots.json and applied_tx_ids populated
    ledger = _ledger_doc("alice")
    assert ledger.get("snapshots") == {}
    assert len(ledger.get("applied_tx_ids") or []) >= 2
    snaps = read_json_file(u_dir / "agent_snapshots.json", {})
    assert "haoke" in snaps and "1" in snaps["haoke"]

    # Legacy platform_sync_status loads & evaluates cleanly via Agent get_overview & list_changes
    overview = tool(client, token, "get_overview")
    assert overview.status_code == 200
    ov_data = overview.get_json()
    assert ov_data["platforms"]["haoke"]["connection_state"] == "connected"
    changes = tool(client, token, "list_changes", {"cursor": ov_data["cursor"]})
    assert changes.status_code == 200 and changes.get_json()["has_changes"] is False


# =====================================================================
# 7. Real-Operation p50 / p95 WAL Write Overhead Benchmark (<= 10 ms)
# =====================================================================


@pytest.mark.perf_budget
def test_real_operation_p95_wal_overhead_within_10ms_budget(workspace):
    """Measure real-operation WAL overhead on custom todo update & track step completion (50 paired runs)."""
    u_dir = user_paths.user_dir("alice")
    todos_path = u_dir / "custom_todos.json"
    projects_path = u_dir / "projects.json"

    plain, _ = workspace_svc.create_custom_record("alice", {"text": "基准普通待办"}, actor="web")
    tr = project_store.create_track("alice", {"name": "基准主线"}, actor="web")
    step = project_store.create_task("alice", tr["id"], {"name": "基准步骤"}, actor="web")
    baseline_step = project_store.create_task("alice", tr["id"], {"name": "对照步骤"}, actor="web")

    def _raw_todo_update(idx: int):
        def mutate(rows):
            for t in rows:
                if t.get("id") == plain["id"]:
                    t["text"] = f"base-{idx}"
                    t["updated_at"] = f"2026-12-29T12:00:{idx:02d}+08:00"
            return rows
        locked_json_update(todos_path, [], mutate)
        agent_ledger.record_entity_event("alice", "custom_todo", "updated", plain["id"], {"text": f"base-{idx}"}, actor="web")

    def _pre_r2_track_step_toggle(idx: int):
        done = bool(idx % 2 == 0)
        ts = f"2026-12-29T12:01:{idx:02d}+08:00"

        def mut_todo(rows):
            for t in rows:
                if t.get("id") == baseline_step["id"]:
                    t["done"] = done
                    t["completed_at"] = ts if done else None
                    t["updated_at"] = ts
            return rows

        def mut_proj(state):
            for p in state.get("projects", []):
                if p.get("id") == tr["id"]:
                    p["last_progress_at"] = ts
            return state

        locked_json_update(todos_path, [], mut_todo)
        locked_json_update(projects_path, {}, mut_proj)  # pre-R2 redundant write eliminated in R2!
        agent_ledger.record_entity_event("alice", "custom_todo", "completed" if done else "reopened", baseline_step["id"], {"done": done}, actor="web")

    # An even number of toggles leaves both steps pending for the first timed pair.
    for i in range(6):
        _raw_todo_update(i)
        workspace_svc.update_custom_record("alice", plain["id"], {"text": f"warm-{i}"}, actor="web")
        _pre_r2_track_step_toggle(i)
        project_store.update_task("alice", tr["id"], step["id"], {"done": bool(i % 2 == 0)}, actor="web")

    n_runs = 50
    todo_base_ms: list[float] = []
    todo_wal_ms: list[float] = []
    step_pre_r2_ms: list[float] = []
    step_r2_wal_ms: list[float] = []

    for i in range(n_runs):
        t0 = time.perf_counter()
        _raw_todo_update(i)
        todo_base_ms.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        workspace_svc.update_custom_record("alice", plain["id"], {"text": f"wal-{i}"}, actor="web")
        todo_wal_ms.append((time.perf_counter() - t1) * 1000.0)

        t2 = time.perf_counter()
        _pre_r2_track_step_toggle(i)
        step_pre_r2_ms.append((time.perf_counter() - t2) * 1000.0)

        t3 = time.perf_counter()
        updated = project_store.update_task("alice", tr["id"], step["id"], {"done": bool(i % 2 == 0)}, actor="web")
        step_r2_wal_ms.append((time.perf_counter() - t3) * 1000.0)
        assert updated["done"] == (i % 2 == 0)

    def _pct(values: list[float], p: float) -> float:
        s = sorted(values)
        return s[min(len(s) - 1, int(len(s) * p))]

    todo_base_p50, todo_base_p95 = _pct(todo_base_ms, 0.50), _pct(todo_base_ms, 0.95)
    todo_wal_p50, todo_wal_p95 = _pct(todo_wal_ms, 0.50), _pct(todo_wal_ms, 0.95)
    todo_delta_p50 = todo_wal_p50 - todo_base_p50
    todo_delta_p95 = todo_wal_p95 - todo_base_p95

    step_pre_p50, step_pre_p95 = _pct(step_pre_r2_ms, 0.50), _pct(step_pre_r2_ms, 0.95)
    step_r2_p50, step_r2_p95 = _pct(step_r2_wal_ms, 0.50), _pct(step_r2_wal_ms, 0.95)
    step_delta_p50 = step_r2_p50 - step_pre_p50
    step_delta_p95 = step_r2_p95 - step_pre_p95

    print(
        f"\n[R5 Benchmark - Custom Todo Update ({n_runs} paired runs)]\n"
        f"  Baseline (raw primary+ledger): p50={todo_base_p50:.2f}ms  p95={todo_base_p95:.2f}ms\n"
        f"  R2 WAL (real update_custom):   p50={todo_wal_p50:.2f}ms  p95={todo_wal_p95:.2f}ms\n"
        f"  WAL Overhead Delta:            p50={todo_delta_p50:+.2f}ms  p95={todo_delta_p95:+.2f}ms (target <= 10.00ms)\n"
        f"[R5 Benchmark - Track Step Completion ({n_runs} paired runs)]\n"
        f"  Pre-R2 (todo+projects+ledger): p50={step_pre_p50:.2f}ms  p95={step_pre_p95:.2f}ms\n"
        f"  R2 WAL (0 projects.json write):p50={step_r2_p50:.2f}ms  p95={step_r2_p95:.2f}ms\n"
        f"  Net Delta vs Pre-R2:           p50={step_delta_p50:+.2f}ms  p95={step_delta_p95:+.2f}ms (target <= 10.00ms)"
    )

    assert todo_delta_p95 <= 10.0, f"Custom todo WAL p95 overhead {todo_delta_p95:.2f}ms exceeded 10ms budget"
    assert step_delta_p95 <= 10.0, f"Track step WAL p95 net delta {step_delta_p95:.2f}ms exceeded 10ms budget"
