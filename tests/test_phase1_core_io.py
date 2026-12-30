"""Phase 1 core I/O & auth optimization regression and performance tests."""
from __future__ import annotations

import gc
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import app as dashboard
import auth
import capacity_guard
import http_sync
import platform_sync
import runtime_metrics
import settings
import storage


def _make_auth_client(username: str):
    client = dashboard.app.test_client()
    identity = auth.session_identity(username)
    assert identity is not None
    with client.session_transaction() as sess:
        sess.update(
            username=username,
            account_id=identity[0],
            session_version=identity[1],
            _csrf_token="test-csrf",
        )
    return client


def test_auth_users_cache_reads_disk_at_most_once_and_invalidates_on_mutations(isolated_data, monkeypatch):
    auth.invalidate_users_cache()
    assert auth.register("alice", "password1")[0]
    identity = auth.session_identity("alice")
    assert identity is not None

    users_file = isolated_data / "users.json"
    read_calls = 0
    original_read_json = storage.read_json_file

    def counting_read_json(path, default):
        nonlocal read_calls
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(users_file)):
            read_calls += 1
        return original_read_json(path, default)

    auth.invalidate_users_cache()
    monkeypatch.setattr(auth, "read_json_file", counting_read_json)

    # First lookup reads from disk once; subsequent 50 lookups hit mtime/size cache.
    for _ in range(50):
        assert auth.validate_session_identity("alice", identity[0], identity[1]) is True
        assert auth.session_identity("alice") == identity
    assert read_calls == 1

    # Revoking sessions invalidates cache and bumps session_version immediately.
    ok, new_ver = auth.revoke_other_sessions("alice", "password1")
    assert ok is True and new_ver == identity[1] + 1
    assert auth.validate_session_identity("alice", identity[0], identity[1]) is False
    assert auth.validate_session_identity("alice", identity[0], new_ver) is True

    # Deleting users.json invalidates cache and returns no user.
    users_file.unlink()
    assert auth.session_identity("alice") is None


def test_auth_users_cache_isolates_different_data_dirs(isolated_data, tmp_path, monkeypatch):
    auth.invalidate_users_cache()
    assert auth.register("alice", "password1")[0]
    id1 = auth.session_identity("alice")
    assert id1 is not None

    other_dir = tmp_path / "other_data"
    other_dir.mkdir()
    monkeypatch.setattr(auth, "DATA_DIR", other_dir)
    monkeypatch.setattr(auth, "USERS_FILE", other_dir / "users.json")

    # Switching DATA_DIR must never return cached user data from the previous DATA_DIR.
    assert auth.session_identity("alice") is None
    assert auth.user_exists("alice") is False

    assert auth.register("alice", "password2")[0]
    id2 = auth.session_identity("alice")
    assert id2 is not None and id2[0] != id1[0]


def test_request_g_cache_avoids_repeated_users_reads_and_respects_revocation(isolated_data, monkeypatch):
    auth.invalidate_users_cache()
    assert auth.register("alice", "password1")[0]
    identity = auth.session_identity("alice")
    assert identity is not None

    # Seed several user JSON files that a single request will read.
    user_folder = isolated_data / "users" / "alice"
    for i in range(10):
        storage.write_json_file(user_folder / f"item_{i}.json", {"idx": i})

    users_file = isolated_data / "users.json"
    read_calls = 0
    stat_calls = 0
    original_read_json = storage.read_json_file
    original_stat = os.stat

    def counting_read_json(path, default):
        nonlocal read_calls
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(users_file)):
            read_calls += 1
        return original_read_json(path, default)

    def counting_stat(path, *args, **kwargs):
        nonlocal stat_calls
        try:
            if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(users_file)):
                stat_calls += 1
        except (TypeError, ValueError):
            pass
        return original_stat(path, *args, **kwargs)

    auth.invalidate_users_cache()
    monkeypatch.setattr(auth, "read_json_file", counting_read_json)
    monkeypatch.setattr(os, "stat", counting_stat)

    with dashboard.app.test_request_context("/api/projects"):
        assert auth.validate_session_identity("alice", identity[0], identity[1]) is True
        with auth.identity_scope("alice", identity):
            for i in range(10):
                assert storage.read_json_file(user_folder / f"item_{i}.json", {}) == {"idx": i}
        # Cold cache: at most 1 disk read of users.json across all 10 read_json_file calls (20 checks).
        assert read_calls == 1
        assert stat_calls <= 1

    # Warm cache on a second request: 0 disk reads and exactly 1 stat for the whole request.
    read_calls = 0
    stat_calls = 0
    with dashboard.app.test_request_context("/api/projects"):
        assert auth.validate_session_identity("alice", identity[0], identity[1]) is True
        with auth.identity_scope("alice", identity):
            for i in range(10):
                assert storage.read_json_file(user_folder / f"item_{i}.json", {}) == {"idx": i}
            # 2,000 hot-path check_storage_identity calls must stay well under 20ms.
            t0 = time.perf_counter()
            target_path = user_folder / "item_0.json"
            for _ in range(2000):
                auth.check_storage_identity(target_path)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 20.0, f"2000 check_storage_identity calls took {elapsed_ms:.2f}ms"
        assert read_calls == 0
        assert stat_calls == 1

        # Mid-request revocation must immediately invalidate flask.g cache and raise AccountIdentityChanged.
        ok, new_ver = auth.revoke_other_sessions("alice", "password1")
        assert ok is True and new_ver == identity[1] + 1
        with auth.identity_scope("alice", identity):
            with pytest.raises(auth.AccountIdentityChanged):
                storage.read_json_file(user_folder / "item_0.json", {})


def test_request_delete_and_reregister_isolation(isolated_data):
    assert auth.register("alice", "password1")[0]
    old_client = _make_auth_client("alice")
    assert old_client.get("/api/projects").status_code == 200

    ok, err = auth.delete_account("alice", "password1", auth.DELETE_CONFIRMATION, before_delete=lambda: None)
    assert ok is True and err is None
    assert auth.register("alice", "password2")[0]

    # Old cookie must still be rejected after re-registration.
    assert old_client.get("/api/projects").status_code == 401


def test_storage_path_locks_reclaim_idle_locks_and_preserve_mutual_exclusion(isolated_data):
    # Accessing hundreds of distinct paths must not leak entries in _path_locks.
    for i in range(200):
        p = isolated_data / f"ephemeral_{i}.json"
        storage.write_json_file(p, {"i": i})
        assert storage.read_json_file(p, {}) == {"i": i}

    gc.collect()
    assert len(storage._path_locks) == 0

    # Concurrent threads accessing the same file must still share the exact same lock.
    shared = isolated_data / "concurrent_counter.json"
    storage.write_json_file(shared, {"count": 0})

    def bump():
        for _ in range(20):
            storage.locked_json_update(shared, {"count": 0}, lambda d: {"count": d["count"] + 1})

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(bump) for _ in range(4)]
        for f in futs:
            f.result(timeout=10)

    assert storage.read_json_file(shared, {}) == {"count": 80}
    gc.collect()
    assert len(storage._path_locks) == 0


def test_http_sync_eliminates_fsync_storm_for_30_jobs(isolated_data, monkeypatch):
    assert auth.register("alice", "password1")[0]
    fsync_calls = 0
    original_fsync = os.fsync

    def counting_fsync(fd):
        nonlocal fsync_calls
        fsync_calls += 1
        return original_fsync(fd)

    # Reset throttle timer so we measure a clean burst.
    monkeypatch.setattr(http_sync, "_last_persist_at", 0.0)
    monkeypatch.setattr(os, "fsync", counting_fsync)

    done_count = 0
    done_lock = threading.Lock()
    all_done = threading.Event()

    def on_done():
        nonlocal done_count
        with done_lock:
            done_count += 1
            if done_count == 30:
                all_done.set()

    for i in range(30):
        assert http_sync.submit_http_sync("alice", f"plat_{i}", lambda: {"ok": True}, on_finished=on_done)

    assert all_done.wait(timeout=10)
    assert fsync_calls == 0

    snap = http_sync.get_snapshot()
    assert snap["queued"] == 0 and snap["running"] == 0
    assert snap["platforms"]["plat_0"]["success"] == 1

    http_sync.flush_snapshot()
    assert fsync_calls == 0
    persisted = json.loads((isolated_data / "runtime_sync_snapshot.json").read_text(encoding="utf-8"))
    assert persisted["platforms"]["plat_0"]["success"] == 1


def test_capacity_guard_600_users_under_5ms_and_immediate_updates(isolated_data, monkeypatch):
    monkeypatch.setattr(settings, "CAPACITY_MAX_TOTAL_USERS", 1000)
    monkeypatch.setattr(settings, "CAPACITY_MAX_ACTIVE_USERS", 1000)
    monkeypatch.setattr(settings, "CAPACITY_MAX_CONNECTED_PLATFORMS", 2000)
    monkeypatch.setattr(settings, "CAPACITY_GUARD_ENABLED", True)
    monkeypatch.setattr(settings, "REGISTRATION_ENABLED", True)
    capacity_guard.reset_cache()

    # Seed 600 users and 600 platform_sync_status.json files directly.
    now_iso = capacity_guard._now().isoformat()
    users_payload = {}
    users_dir = isolated_data / "users"
    users_dir.mkdir(parents=True, exist_ok=True)
    for i in range(600):
        uname = f"user_{i:04d}"
        users_payload[uname] = {
            "account_id": f"acc_{i:04d}",
            "status": "active",
            "session_version": 1,
            "created_at": now_iso,
            "last_login_at": now_iso,
            "password_hash": "pbkdf2:sha256:1$salt$hash",
        }
        udir = users_dir / uname
        udir.mkdir(exist_ok=True)
        (udir / "platform_sync_status.json").write_text(
            json.dumps({
                "version": 1,
                "platforms": {
                    "canvas": {"connection_state": "connected"},
                    "haoke": {"connection_state": "connected" if i % 2 == 0 else "unconfigured"},
                },
            }),
            encoding="utf-8",
        )
    storage.write_json_file(isolated_data / "users.json", users_payload)
    capacity_guard.reset_cache()

    # Warm initial index.
    warm = capacity_guard.evaluate(force=True)
    assert warm.registration_open is True
    assert warm.metrics["total_users"] == 600
    assert warm.metrics["active_users"] == 600
    assert warm.metrics["connected_platforms"] == 900

    # Measure warm evaluate(force=True) and evaluate() across 10 runs: must be <= 5ms!
    t0 = time.perf_counter()
    for _ in range(10):
        d = capacity_guard.evaluate(force=True)
        assert d.metrics["connected_platforms"] == 900
    avg_force_ms = (time.perf_counter() - t0) * 1000.0 / 10.0
    assert avg_force_ms <= 5.0, f"capacity_guard.evaluate(force=True) took {avg_force_ms:.2f}ms (> 5ms)"

    # Connecting a platform updates count immediately even without force=True.
    platform_sync.mark_connected("user_0001", "haoke")
    d2 = capacity_guard.evaluate()
    assert d2.metrics["connected_platforms"] == 901

    # Disconnecting updates count immediately.
    platform_sync.mark_disconnected("user_0001", "haoke", has_cache=False)
    d3 = capacity_guard.evaluate()
    assert d3.metrics["connected_platforms"] == 900

    # Changing threshold via settings takes effect immediately even without reset_cache().
    monkeypatch.setattr(settings, "CAPACITY_MAX_TOTAL_USERS", 600)
    d4 = capacity_guard.evaluate()
    assert d4.registration_open is False
    assert d4.reason == capacity_guard.REASON_TOTAL_USERS

    # Raising threshold reopens immediately.
    monkeypatch.setattr(settings, "CAPACITY_MAX_TOTAL_USERS", 1000)
    assert capacity_guard.evaluate().registration_open is True


def test_runtime_metrics_buffers_without_blocking_fsync_and_preserves_format(isolated_data, monkeypatch, caplog):
    fsync_calls = 0
    original_fsync = os.fsync

    def counting_fsync(fd):
        nonlocal fsync_calls
        fsync_calls += 1
        return original_fsync(fd)

    monkeypatch.setattr(os, "fsync", counting_fsync)
    # Force summary to trigger on next request_finished.
    monkeypatch.setattr(runtime_metrics, "_last_summary_at", 0.0)
    runtime_metrics.flush()

    with caplog.at_level(logging.INFO, logger="runtime"):
        caplog.clear()
        for i in range(10):
            runtime_metrics.request_started()
            runtime_metrics.request_finished("api_projects", "GET", 200, 0.0123)
        runtime_metrics.flush()

    assert fsync_calls == 0
    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == "runtime"]
    web_events = [r for r in records if r.get("event") == "web"]
    summary_events = [r for r in records if r.get("event") == "web_summary"]
    assert len(web_events) == 10
    assert web_events[0]["endpoint"] == "api_projects"
    assert web_events[0]["method"] == "GET"
    assert web_events[0]["status"] == 200
    assert len(summary_events) >= 1
    persisted = json.loads((isolated_data / "runtime_web_snapshot.json").read_text(encoding="utf-8"))
    assert "local_api_samples_5m" in persisted
