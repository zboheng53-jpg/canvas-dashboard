"""Comprehensive tests for Phase 2B SQLite WAL engine, zero-loss migration, and 5,000-user benchmarks."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import sqlite3
import statistics
import time

import pytest

import db
from storage import JsonFileCorruptionError


@pytest.fixture(autouse=True)
def _cleanup_db_pools():
    yield
    db.close_all_connections()


def _write_json(path: Path, payload) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    path.write_bytes(raw)
    return raw


def _seed_rich_legacy_data(data_dir: Path) -> dict[str, int]:
    """Populate a realistic multi-user legacy JSON directory with all entity types."""
    _write_json(
        data_dir / "users.json",
        {
            "alice": {
                "account_id": "acc_alice_001",
                "password_hash": "scrypt:hash_alice",
                "status": "active",
                "session_version": 3,
                "created_at": "2026-09-01T08:00:00+08:00",
                "last_login_at": "2026-12-25T10:00:00+08:00",
            },
            "bob": {
                "account_id": "acc_bob_002",
                "password_hash": "scrypt:hash_bob",
                "status": "active",
                "session_version": 1,
                "created_at": "2026-09-02T08:00:00+08:00",
                "last_login_at": None,
            },
        },
    )
    _write_json(
        data_dir / ".account_deletion_ledger.json",
        {
            "deleted_accounts": {
                "acc_deleted_999": {
                    "deleted_at": "2026-10-01T00:00:00Z",
                    "reason": "user_requested",
                }
            }
        },
    )
    _write_json(
        data_dir / "term_config.json",
        {"semesters": [{"term_label": "2026-2027-1", "start_date": "2026-09-07", "weeks": 18}]},
    )
    _write_json(
        data_dir / "holiday_cache.json",
        {"holidays": [{"date": "2026-10-01", "name": "国庆节"}], "source": "static"},
    )

    # --- Alice's full workspace ---
    alice_dir = data_dir / "users" / "alice"
    _write_json(
        alice_dir / "dashboard_preferences.json",
        {"version": 3, "visible_todo_sources": ["canvas", "haoke", "custom"], "completed_retention_days": 14},
    )
    _write_json(
        alice_dir / "agent_preferences.json",
        {"include_personal": True, "dnd_start": "23:00", "dnd_end": "07:00"},
    )
    _write_json(
        alice_dir / "config.json",
        {
            "calendar_feed_url": "https://canvas.tongji.edu.cn/feeds/calendars/user_alice.ics",
            "canvas_connection_revision": 2,
            "haoke_username": "2250001",
            "haoke_password_encrypted": "gAAAAAB_fake_enc",
            "haoke_connection_revision": 4,
            "zhixuemeng_token": "zxm_tok_123",
            "ketangpai_token": "ktp_tok_456",
            "tongjioj_cookie": "oj_cookie_789",
            "custom_misc_flag": True,
        },
    )
    _write_json(alice_dir / "zhihuishu_cookies.json", [{"name": "CASLOGC", "value": "xyz"}])
    _write_json(
        alice_dir / "custom_tags.json",
        {
            "next_id": 3,
            "tags": [
                {"id": 1, "name": "科研", "color": "indigo", "sort_order": 0, "created_at": "2026-09-05T10:00:00+08:00"},
                {"id": 2, "name": "社团", "color": "emerald", "sort_order": 1, "created_at": "2026-09-06T10:00:00+08:00"},
            ],
        },
    )
    _write_json(
        alice_dir / "projects.json",
        {
            "version": 4,
            "next_project_id": 2,
            "projects": [
                {
                    "id": 1,
                    "name": "毕业设计",
                    "objective": "完成系统架构与论文",
                    "due_date": "2027-05-01",
                    "status": "active",
                    "sort_order": 0,
                    "created_at": "2026-09-10T09:00:00+08:00",
                    "updated_at": "2026-12-01T09:00:00+08:00",
                }
            ],
        },
    )
    _write_json(
        alice_dir / "custom_todos.json",
        [
            {
                "id": 1,
                "text": "提交开题报告",
                "details": "包含实验设计",
                "done": False,
                "due_date": "2026-12-30",
                "highlighted": True,
                "tag_id": 1,
                "track_id": 1,
                "track_order": 0,
                "tracking_state": "active",
                "labels": ["重要"],
                "subtasks": [{"id": "s1", "text": "写大纲", "done": True}],
                "created_at": "2026-12-01T10:00:00+08:00",
                "updated_at": "2026-12-20T10:00:00+08:00",
            },
            {
                "id": 2,
                "text": "社团招新海报",
                "done": True,
                "due_date": "2026-12-15",
                "tag_id": 2,
                "track_id": None,
                "completed_at": "2026-12-14T18:00:00+08:00",
                "created_at": "2026-12-02T10:00:00+08:00",
                "updated_at": "2026-12-14T18:00:00+08:00",
            },
            {
                "id": 3,
                "text": "带失效标签的旧待办",
                "done": False,
                "tag_id": 999,  # dangling tag_id must normalize to NULL for FK integrity
                "track_id": 888,  # dangling track_id must normalize to NULL for FK integrity
                "created_at": "2026-12-03T10:00:00+08:00",
            },
        ],
    )
    _write_json(alice_dir / "custom_todos_meta.json", {"next_id": 10})
    _write_json(
        alice_dir / "recurring_todos.json",
        {
            "version": 1,
            "next_series_id": 2,
            "series": [
                {
                    "id": 1,
                    "title": "每周组会汇报",
                    "details": "准备 PPT",
                    "first_due_date": "2026-09-14",
                    "interval_weeks": 1,
                    "tag_id": 1,
                    "rule_segments": [{"effective_from": "2026-09-14", "interval_weeks": 1, "end_date": None}],
                    "occurrences": {
                        "2026-09-14": {"status": "completed", "completed_at": "2026-09-14T15:00:00+08:00"},
                        "2026-09-21": {"status": "skipped"},
                    },
                    "created_at": "2026-09-10T10:00:00+08:00",
                    "updated_at": "2026-09-21T10:00:00+08:00",
                }
            ],
        },
    )
    _write_json(
        alice_dir / "course_schedule.json",
        {
            "term": "2026-2027-1",
            "semester_start": "2026-09-07",
            "updated_at": "2026-09-07T08:00:00+08:00",
            "courses": [{"code": "CS101", "name": "操作系统", "weekday": 1, "start_section": 1, "end_section": 2}],
        },
    )
    _write_json(
        alice_dir / "schedule_items.json",
        {
            "recurring": [
                {"id": 1, "title": "实验室值班", "weekday": 3, "start_time": "14:00", "end_time": "16:00", "location": "济事楼"}
            ],
            "one_off": [
                {"id": 1, "title": "导师面谈", "date": "2026-12-28", "start_time": "10:00", "end_time": "11:00"}
            ],
        },
    )
    _write_json(
        alice_dir / "platform_sync_status.json",
        {
            "version": 1,
            "platforms": {
                "canvas": {
                    "connection_state": "connected",
                    "data_state": "fresh",
                    "last_success_at": "2026-12-25T10:00:00+08:00",
                    "consecutive_failures": 0,
                    "calendar_eligible": True,
                },
                "haoke": {
                    "connection_state": "needs_reauth",
                    "data_state": "cached",
                    "consecutive_failures": 2,
                    "error_code": "auth_expired",
                },
            },
        },
    )
    _write_json(
        alice_dir / "canvas_cache.json",
        [
            {"id": "canvas:assignment:101", "title": "Lab 1", "course": "OS", "due_ts": "2026-12-29T23:59:00+08:00"},
            {"id": "canvas:assignment:102", "title": "Lab 2", "course": "OS", "due_ts": "2027-01-05"},
        ],
    )
    _write_json(
        alice_dir / "haoke_cache.json",
        {
            "fetched_at": 1766650000.0,
            "items": [
                {"id": 5001, "title": "好课作业1", "course": "高数", "due_ts": "2026-12-31T23:59:00+08:00", "type": "作业"}
            ],
        },
    )
    _write_json(
        alice_dir / "canvas_state.json",
        {
            "completed": ["canvas:assignment:101"],
            "hidden": ["canvas:assignment:102"],
            "highlighted": ["canvas:assignment:101"],
            "deleted": [],
            "overrides": {"canvas:assignment:101": {"title": "Lab 1 (已改名)"}},
            "notes": {"canvas:assignment:101": "已提交 PDF"},
            "completed_at": {"canvas:assignment:101": "2026-12-25T09:00:00+08:00"},
            "tracking": {"canvas:assignment:102": {"tracking_state": "someday", "snooze_until": None, "last_reviewed_at": None}},
        },
    )
    _write_json(
        alice_dir / "haoke_state.json",
        {
            "completed": [5001],
            "hidden": [],
            "highlighted": [],
            "deleted": [],
            "overrides": {},
        },
    )
    _write_json(
        alice_dir / "external_subtasks.json",
        {
            "canvas:canvas:assignment:101": {
                "subtasks": [{"id": "es1", "text": "写测试", "done": True}],
                "updated_at": "2026-12-25T09:30:00Z",
            }
        },
    )
    _write_json(
        alice_dir / "agent_token.json",
        {
            "v2_cutover": True,
            "tokens": [
                {
                    "id": "tok_1",
                    "name": "Cursor MCP",
                    "token_hash": "hash_alice_tok_1",
                    "tier": "full_collaborate",
                    "scopes": ["read", "academic_write", "write"],
                    "revoked": False,
                    "verified": True,
                    "created_at": "2026-12-01T00:00:00+08:00",
                }
            ],
        },
    )
    _write_json(
        alice_dir / "apple_calendar.json",
        {"token_hash": "apple_hash_alice_1", "created_at": "2026-12-01T00:00:00+08:00"},
    )
    _write_json(
        alice_dir / "agent_changes.json",
        {
            "epoch": "epoch_alice_01",
            "sequence": 2,
            "preferences_version": 1,
            "events": [
                {
                    "seq": 1,
                    "type": "custom_todo_created",
                    "entity_type": "custom_todo",
                    "entity_id": "custom:1",
                    "action": "created",
                    "source": "custom",
                    "actor": "web",
                    "at": "2026-12-01T02:00:00Z",
                    "title": "提交开题报告",
                },
                {
                    "seq": 2,
                    "type": "assignment_completed",
                    "entity_type": "platform_assignment",
                    "entity_id": "canvas:canvas:assignment:101",
                    "action": "complete",
                    "source": "canvas",
                    "actor": "agent:tok_1",
                    "at": "2026-12-25T01:00:00Z",
                },
            ],
            "snapshots": {"canvas": {"items": {"canvas:canvas:assignment:101": {"title": "Lab 1"}}, "missing": {}}},
            "health": {"canvas": "connected", "haoke": "needs_reauth"},
            "stamps": {"canvas": "2026-12-25T10:00:00+08:00"},
        },
    )

    # --- Bob's minimal workspace ---
    bob_dir = data_dir / "users" / "bob"
    _write_json(
        bob_dir / "custom_todos.json",
        [{"id": 1, "text": "Bob 待办", "done": False, "created_at": "2026-12-10T10:00:00+08:00"}],
    )
    _write_json(
        bob_dir / "tongjioj_cache.json",
        {"fetched_at": 1766651000.0, "items": [{"id": "oj_99", "title": "实验三", "course": "数据结构"}]},
    )

    return {
        "users": 2,
        "todos": 4,
        "tracks": 1,
        "custom_tags": 2,
        "recurring_series": 1,
        "schedule_items": 2,
        "platform_items": 4,
        "platform_item_states": 3,
        "ledger_events": 2,
    }


# ---------------------------------------------------------------------------
# 1. DDL, PRAGMAs, Dynamic DATA_DIR Isolation, Transactions & Health Helpers
# ---------------------------------------------------------------------------

def test_schema_ddl_and_pragmas(tmp_path):
    conn = db.get_connection(tmp_path)

    # Verify all required tables exist
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    expected_tables = {
        "schema_migrations",
        "users",
        "account_deletion_ledger",
        "user_preferences",
        "platform_credentials",
        "platform_sync_status",
        "platform_items",
        "platform_item_states",
        "external_subtasks",
        "custom_tags",
        "tracks",
        "todos",
        "recurring_series",
        "recurring_occurrences",
        "course_schedules",
        "schedule_items",
        "agent_tokens",
        "apple_calendar_tokens",
        "ledger_meta",
        "ledger_events",
        "sync_jobs",
        "term_config",
        "holiday_cache",
    }
    assert expected_tables.issubset(tables)

    # Verify required indexes exist
    indexes = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    for idx_name in (
        "idx_todos_account_done_track",
        "idx_platform_items_due",
        "idx_sync_jobs_queue",
        "idx_agent_tokens_hash",
    ):
        assert idx_name in indexes

    # Verify PRAGMAs
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA cache_size").fetchone()[0] == -32000
    assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1  # ON
    assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 1000

    ok, msgs = db.quick_check(tmp_path)
    assert ok is True
    assert msgs == ["ok"]


def test_dynamic_data_dir_isolation(tmp_path, monkeypatch):
    dir_a = tmp_path / "env_a"
    dir_b = tmp_path / "env_b"

    monkeypatch.setenv("CANVAS_DASHBOARD_DATA_DIR", str(dir_a))
    user_repo = db.UserRepo()
    u_a = user_repo.create_user("user_a", "hash_a")
    assert user_repo.get_by_username("user_a")["account_id"] == u_a["account_id"]

    # Switch CANVAS_DASHBOARD_DATA_DIR dynamically without restarting
    monkeypatch.setenv("CANVAS_DASHBOARD_DATA_DIR", str(dir_b))
    assert user_repo.get_by_username("user_a") is None
    u_b = user_repo.create_user("user_b", "hash_b")
    assert user_repo.get_by_username("user_b")["account_id"] == u_b["account_id"]

    # Switch back to dir_a: user_a still present, user_b absent
    monkeypatch.setenv("CANVAS_DASHBOARD_DATA_DIR", str(dir_a))
    assert user_repo.get_by_username("user_a") is not None
    assert user_repo.get_by_username("user_b") is None


def test_nested_transactions_and_data_version(tmp_path):
    user_repo = db.UserRepo(tmp_path)
    user = user_repo.create_user("tx_user", "hash")
    acc_id = user["account_id"]

    tracker = db.DataVersionTracker(tmp_path)
    assert tracker.has_changed() is False

    # Nested SAVEPOINT rollback should not roll back outer transaction
    with db.transaction(tmp_path, immediate=True) as conn:
        conn.execute(
            "INSERT INTO todos (account_id, id, text, created_at, updated_at) VALUES (?, 1, 'outer', '2026-01-01', '2026-01-01')",
            (acc_id,),
        )
        with pytest.raises(RuntimeError):
            with db.transaction(tmp_path, immediate=True):
                conn.execute(
                    "INSERT INTO todos (account_id, id, text, created_at, updated_at) VALUES (?, 2, 'inner_fail', '2026-01-01', '2026-01-01')",
                    (acc_id,),
                )
                raise RuntimeError("abort inner")

    todos = db.TodoRepo(tmp_path).list_todos(acc_id)
    assert [t["text"] for t in todos] == ["outer"]

    # Simulate another process/connection writing to the same DB -> PRAGMA data_version increments
    other_conn = sqlite3.connect(str(tmp_path / "app.db"), isolation_level=None)
    try:
        other_conn.execute("BEGIN IMMEDIATE")
        other_conn.execute(
            "INSERT INTO todos (account_id, id, text, created_at, updated_at) VALUES (?, 3, 'from_other', '2026-01-01', '2026-01-01')",
            (acc_id,),
        )
        other_conn.execute("COMMIT")
    finally:
        other_conn.close()

    assert tracker.has_changed() is True
    assert tracker.has_changed() is False


# ---------------------------------------------------------------------------
# 2. Zero-Loss JSON -> SQLite Migration, 9-Entity Gate & Idempotency
# ---------------------------------------------------------------------------

def test_zero_loss_json_to_sqlite_migration_and_idempotency(tmp_path):
    expected_counts = _seed_rich_legacy_data(tmp_path)

    # Snapshot raw bytes of original JSON files before migration
    users_before = (tmp_path / "users.json").read_bytes()
    alice_todos_before = (tmp_path / "users" / "alice" / "custom_todos.json").read_bytes()

    result = db.migrate_json_to_sqlite(tmp_path)
    assert result.status == "migrated"
    assert result.db_path == tmp_path / "app.db"
    assert result.counts == expected_counts
    assert result.archive_marker_path is not None and result.archive_marker_path.exists()
    assert not (tmp_path / db.MIGRATING_DB_FILENAME).exists()

    # Original JSON files are 100% preserved and unmodified
    assert (tmp_path / "users.json").read_bytes() == users_before
    assert (tmp_path / "users" / "alice" / "custom_todos.json").read_bytes() == alice_todos_before

    # Verify integrity & foreign keys on final DB
    conn = db.get_connection(tmp_path)
    assert db.integrity_check(conn)[0] is True
    assert db.foreign_key_check(conn)[0] is True

    # Verify migrated data fidelity via repositories & direct queries
    user_repo = db.UserRepo(tmp_path)
    alice = user_repo.get_by_username("alice")
    assert alice["account_id"] == "acc_alice_001"
    assert alice["session_version"] == 3
    assert user_repo.is_account_deleted("acc_deleted_999") is True

    todo_repo = db.TodoRepo(tmp_path)
    alice_todos = todo_repo.list_todos("acc_alice_001")
    assert len(alice_todos) == 3
    assert alice_todos[0]["text"] == "提交开题报告"
    assert alice_todos[0]["tag_id"] == 1
    assert alice_todos[0]["track_id"] == 1
    assert alice_todos[0]["subtasks"] == [{"id": "s1", "text": "写大纲", "done": True}]
    # Dangling refs normalized cleanly
    assert alice_todos[2]["tag_id"] is None
    assert alice_todos[2]["track_id"] is None

    plat_repo = db.PlatformRepo(tmp_path)
    canvas_items = plat_repo.list_items("acc_alice_001", "canvas")
    assert len(canvas_items) == 2
    st_101 = plat_repo.get_item_state("acc_alice_001", "canvas", "canvas:assignment:101")
    assert st_101["local_completion"] == "completed"
    assert st_101["override_title"] == "Lab 1 (已改名)"
    assert st_101["note"] == "已提交 PDF"
    st_102 = plat_repo.get_item_state("acc_alice_001", "canvas", "canvas:assignment:102")
    assert st_102["ignored"] is True
    assert st_102["tracking_state"] == "someday"

    ledger_repo = db.LedgerRepo(tmp_path)
    changes = ledger_repo.get_changes_since("acc_alice_001", 0)
    assert changes["epoch"] == "epoch_alice_01"
    assert changes["sequence"] == 2
    assert len(changes["events"]) == 2
    assert changes["events"][1]["actor"] == "agent:tok_1"

    # Verify recurring occurrences, external subtasks, agent tokens, apple calendar, term_config, holiday_cache
    assert conn.execute("SELECT COUNT(*) FROM recurring_occurrences WHERE account_id='acc_alice_001'").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM external_subtasks WHERE account_id='acc_alice_001'").fetchone()[0] == 1
    assert conn.execute("SELECT tier FROM agent_tokens WHERE token_hash='hash_alice_tok_1'").fetchone()[0] == "full_collaborate"
    assert conn.execute("SELECT account_id FROM apple_calendar_tokens WHERE token_hash='apple_hash_alice_1'").fetchone()[0] == "acc_alice_001"
    assert conn.execute("SELECT COUNT(*) FROM term_config").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM holiday_cache").fetchone()[0] == 1

    # Idempotency: second call is a no-op
    second = db.migrate_json_to_sqlite(tmp_path)
    assert second.status == "already_migrated"
    assert second.counts == expected_counts


def test_migrate_empty_dir_initializes_clean_db(tmp_path):
    res = db.migrate_json_to_sqlite(tmp_path)
    assert res.status == "initialized_empty"
    assert (tmp_path / "app.db").exists()
    assert all(v == 0 for v in res.counts.values())


# ---------------------------------------------------------------------------
# 3. Fail-Closed Corruption Detection & Verification Gate
# ---------------------------------------------------------------------------

def test_fail_closed_on_corrupt_users_json(tmp_path):
    bad_bytes = b"{not valid json!!!"
    users_path = tmp_path / "users.json"
    users_path.write_bytes(bad_bytes)

    with pytest.raises(JsonFileCorruptionError):
        db.migrate_json_to_sqlite(tmp_path)

    # app.db and app.db.migrating must NOT exist; original file 100% untouched
    assert not (tmp_path / "app.db").exists()
    assert not (tmp_path / db.MIGRATING_DB_FILENAME).exists()
    assert users_path.read_bytes() == bad_bytes


def test_fail_closed_on_corrupt_user_subfile(tmp_path):
    _seed_rich_legacy_data(tmp_path)
    corrupt_path = tmp_path / "users" / "alice" / "custom_todos.json"
    bad_bytes = b'[{"id": 1, "text": "truncated'
    corrupt_path.write_bytes(bad_bytes)

    with pytest.raises(JsonFileCorruptionError):
        db.migrate_json_to_sqlite(tmp_path)

    assert not (tmp_path / "app.db").exists()
    assert not (tmp_path / db.MIGRATING_DB_FILENAME).exists()
    assert corrupt_path.read_bytes() == bad_bytes


def test_fail_closed_on_entity_count_mismatch(tmp_path, monkeypatch):
    _seed_rich_legacy_data(tmp_path)

    orig_count = db._count_entities

    def _tampered_count(conn):
        counts = orig_count(conn)
        counts["todos"] = counts["todos"] - 1
        return counts

    monkeypatch.setattr(db, "_count_entities", _tampered_count)

    with pytest.raises(db.MigrationVerificationError):
        db.migrate_json_to_sqlite(tmp_path)

    assert not (tmp_path / "app.db").exists()
    assert not (tmp_path / db.MIGRATING_DB_FILENAME).exists()


# ---------------------------------------------------------------------------
# 4. Online Hot Backup & Restore
# ---------------------------------------------------------------------------

def test_online_hot_backup_and_restore(tmp_path):
    user_repo = db.UserRepo(tmp_path)
    todo_repo = db.TodoRepo(tmp_path)
    u = user_repo.create_user("backup_user", "pw_hash")
    for i in range(20):
        todo_repo.create_todo(u["account_id"], f"Task {i}")

    backup_file = tmp_path / "backups" / "app_hot.db"
    result_path = db.backup_database(backup_file, tmp_path)
    assert result_path == backup_file.resolve()
    assert backup_file.exists()

    # Open backup independently and verify integrity + full data
    restore_conn = sqlite3.connect(str(backup_file))
    try:
        assert restore_conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert restore_conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        assert restore_conn.execute("SELECT COUNT(*) FROM todos").fetchone()[0] == 20
        assert restore_conn.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0] == 20
    finally:
        restore_conn.close()


# ---------------------------------------------------------------------------
# 5. Repository Unit Tests (SyncJobRepo Priority Queue & TodoRepo Idempotency)
# ---------------------------------------------------------------------------

def test_sync_job_priority_queue_and_dedupe(tmp_path):
    u = db.UserRepo(tmp_path).create_user("sync_user", "pw")
    acc = u["account_id"]
    jobs = db.SyncJobRepo(tmp_path)

    now = time.time()
    j_p2 = jobs.enqueue(acc, "haoke", priority=2, next_run_at=now - 10)
    j_p1 = jobs.enqueue(acc, "canvas", priority=1, next_run_at=now - 5)
    # Dedupe + priority escalation on haoke from P2 -> P0
    j_p0 = jobs.enqueue(acc, "haoke", priority=0, next_run_at=now - 1)
    assert j_p0["id"] == j_p2["id"]
    assert j_p0["priority"] == 0

    claimed = jobs.claim_next("worker-1", now=now, limit=2)
    assert [j["platform"] for j in claimed] == ["haoke", "canvas"]
    assert claimed[0]["status"] == "running"
    assert claimed[0]["attempts"] == 1

    # Retry on failure with backoff
    assert jobs.complete(claimed[0]["id"], status="failed", error="timeout", retry_delay=0.0) is True
    retried = jobs.claim_next("worker-1", now=time.time() + 1, limit=1)
    assert len(retried) == 1
    assert retried[0]["attempts"] == 2
    assert jobs.complete(retried[0]["id"], status="succeeded") is True


def test_todo_repo_idempotency_and_account_isolation(tmp_path):
    users = db.UserRepo(tmp_path)
    u1 = users.create_user("iso_u1", "pw")
    u2 = users.create_user("iso_u2", "pw")
    todos = db.TodoRepo(tmp_path)

    t1 = todos.create_todo(u1["account_id"], "Idempotent task", request_id="req-123")
    t1_dup = todos.create_todo(u1["account_id"], "Idempotent task", request_id="req-123")
    assert t1["id"] == t1_dup["id"]

    # Account isolation: u2 cannot see or modify u1's todo
    assert todos.get_todo(u2["account_id"], t1["id"]) is None
    assert todos.update_todo(u2["account_id"], t1["id"], {"done": True}) is None
    assert todos.delete_todo(u2["account_id"], t1["id"]) is False


# ---------------------------------------------------------------------------
# 6. 5,000-User Scale & Concurrency Performance Benchmark
# ---------------------------------------------------------------------------

def test_5000_users_performance_and_concurrency_benchmark(tmp_path):
    """Benchmark 5,000 isolated accounts:
    - Todo write (with ledger append): median <= 3.0 ms
    - Ledger incremental poll: median <= 0.5 ms
    - Concurrent multi-thread reads & writes: 0 'database is locked' errors
    """
    num_users = 5000
    now = "2026-12-26T00:00:00Z"

    # Bulk seed 5,000 isolated accounts + initial todos + ledger_meta + ledger_events
    with db.transaction(tmp_path, immediate=True) as conn:
        conn.executemany(
            """
            INSERT INTO users (account_id, username, password_hash, status, session_version, created_at)
            VALUES (?, ?, 'hash', 'active', 1, ?)
            """,
            [(f"acc_{i:05d}", f"user_{i:05d}", now) for i in range(num_users)],
        )
        conn.executemany(
            """
            INSERT INTO todos (account_id, id, text, done, created_at, updated_at)
            VALUES (?, 1, 'Initial task', 0, ?, ?)
            """,
            [(f"acc_{i:05d}", now, now) for i in range(num_users)],
        )
        conn.executemany(
            """
            INSERT INTO ledger_meta (account_id, epoch, sequence, preferences_version, updated_at)
            VALUES (?, ?, 1, 0, ?)
            """,
            [(f"acc_{i:05d}", f"ep_{i:05d}", now) for i in range(num_users)],
        )
        conn.executemany(
            """
            INSERT INTO ledger_events (account_id, seq, event_type, entity_type, entity_id, action, source, actor, at)
            VALUES (?, 1, 'custom_todo_created', 'custom_todo', 'custom:1', 'created', 'custom', 'web', ?)
            """,
            [(f"acc_{i:05d}", now) for i in range(num_users)],
        )

    user_repo = db.UserRepo(tmp_path)
    todo_repo = db.TodoRepo(tmp_path)
    ledger_repo = db.LedgerRepo(tmp_path)
    assert user_repo.count_users() == num_users

    # Warm up connection & page cache
    todo_repo.create_todo("acc_00000", "Warmup")
    ledger_repo.get_changes_since("acc_00000", 0)

    # Benchmark 1: Todo write + ledger append latency across 50 accounts
    write_latencies_ms: list[float] = []
    for i in range(50):
        acc = f"acc_{i * 97 % num_users:05d}"
        t0 = time.perf_counter()
        todo_repo.create_todo(acc, f"Bench todo {i}", due_date="2026-12-31")
        write_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    write_median_ms = statistics.median(write_latencies_ms)
    assert write_median_ms <= 3.0, f"Todo write median {write_median_ms:.3f}ms exceeded 3.0ms target"

    # Benchmark 2: Ledger polling latency across 200 accounts
    poll_latencies_ms: list[float] = []
    for i in range(200):
        acc = f"acc_{i * 23 % num_users:05d}"
        t0 = time.perf_counter()
        res = ledger_repo.get_changes_since(acc, 0, limit=50)
        poll_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res["sequence"] >= 1

    poll_median_ms = statistics.median(poll_latencies_ms)
    assert poll_median_ms <= 0.5, f"Ledger poll median {poll_median_ms:.3f}ms exceeded 0.5ms target"

    # Benchmark 3: High-concurrency mixed read/write stress (12 threads: 8 readers + 4 writers)
    locked_errors: list[str] = []
    other_errors: list[str] = []

    def _reader_worker(worker_idx: int) -> int:
        reads = 0
        for step in range(40):
            acc = f"acc_{(worker_idx * 311 + step * 17) % num_users:05d}"
            try:
                todos = todo_repo.list_todos(acc)
                changes = ledger_repo.get_changes_since(acc, 0)
                assert len(todos) >= 1
                assert changes["sequence"] >= 1
                reads += 1
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower():
                    locked_errors.append(str(exc))
                else:
                    other_errors.append(str(exc))
            except Exception as exc:
                other_errors.append(f"{type(exc).__name__}: {exc}")
        return reads

    def _writer_worker(worker_idx: int) -> int:
        writes = 0
        for step in range(25):
            acc = f"acc_{(worker_idx * 503 + step * 13) % num_users:05d}"
            try:
                todo_repo.create_todo(acc, f"Concurrent w{worker_idx}-{step}")
                writes += 1
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower():
                    locked_errors.append(str(exc))
                else:
                    other_errors.append(str(exc))
            except Exception as exc:
                other_errors.append(f"{type(exc).__name__}: {exc}")
        return writes

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(_reader_worker, i) for i in range(8)]
        futures.extend(pool.submit(_writer_worker, i) for i in range(4))
        total_ops = sum(f.result() for f in as_completed(futures))

    assert locked_errors == [], f"Encountered database is locked errors: {locked_errors}"
    assert other_errors == [], f"Encountered unexpected errors: {other_errors}"
    assert total_ops == 8 * 40 + 4 * 25

    ok, msgs = db.quick_check(tmp_path)
    assert ok is True, f"Post-stress quick_check failed: {msgs}"
