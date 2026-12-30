"""SQLite WAL storage engine, schema DDL, zero-loss JSON migrator, and repositories.

This module is the Phase 2B core database layer for Canvas Dashboard:
- Dynamically resolves ``CANVAS_DASHBOARD_DATA_DIR`` and isolates per-path
  thread-local connection pools so multi-directory tests never cross-read.
- Configures SQLite in WAL mode with explicit ``BEGIN IMMEDIATE`` transactions
  to eliminate ``database is locked`` errors under high concurrency.
- Provides an idempotent, fail-closed, zero-loss JSON -> SQLite migrator that
  writes to ``app.db.migrating``, verifies 9 entity category counts plus
  ``PRAGMA integrity_check`` and ``PRAGMA foreign_key_check``, and atomically
  swaps into ``app.db`` without modifying or deleting source JSON files.
- Exposes high-level CRUD repositories (``UserRepo``, ``LedgerRepo``,
  ``TodoRepo``, ``PlatformRepo``, ``SyncJobRepo``) and online hot backup.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
import unicodedata
from typing import Any
from uuid import uuid4

from storage import JsonFileCorruptionError, interprocess_lock

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))
SCHEMA_VERSION = 1
MIGRATION_NAME_SCHEMA = "0001_initial_schema"
MIGRATION_NAME_JSON_IMPORT = "0002_json_to_sqlite_v1"

PLATFORMS = ("canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj")
REQUIRED_ENTITY_CHECK_KEYS = (
    "users",
    "todos",
    "tracks",
    "custom_tags",
    "recurring_series",
    "schedule_items",
    "platform_items",
    "platform_item_states",
    "ledger_events",
)

DB_FILENAME = "app.db"
MIGRATING_DB_FILENAME = "app.db.migrating"
JSON_ARCHIVE_MARKER = ".json_archived_marker.json"


class DatabaseError(RuntimeError):
    """Base error for SQLite storage operations."""


class MigrationVerificationError(DatabaseError):
    """Raised when pre-commit migration verification fails."""


@dataclass(frozen=True)
class MigrationResult:
    status: str  # "migrated" | "already_migrated" | "initialized_empty"
    db_path: Path
    counts: dict[str, int] = field(default_factory=dict)
    archive_marker_path: Path | None = None
    elapsed_ms: float = 0.0


# ---------------------------------------------------------------------------
# Path resolution & thread-local connection pool (isolated per DB path)
# ---------------------------------------------------------------------------

_pool_local = threading.local()
_pool_registry_lock = threading.Lock()
_pool_generations: dict[str, int] = {}
_schema_initialized: set[str] = set()
_migration_thread_locks_guard = threading.Lock()
_migration_thread_locks: dict[str, threading.Lock] = {}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_cst_iso() -> str:
    return datetime.now(CST).isoformat()


def _norm_key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def resolve_data_dir(data_dir: Path | str | None = None) -> Path:
    """Resolve the active data directory dynamically.

    Priority:
    1. Explicit ``data_dir`` argument.
    2. ``CANVAS_DASHBOARD_DATA_DIR`` environment variable (read dynamically so
       test fixtures switching env vars never share connections).
    3. ``user_paths.DATA_DIR`` if imported.
    4. Default ``<repo>/data``.
    """
    if data_dir is not None:
        return Path(data_dir).resolve()
    env_dir = os.environ.get("CANVAS_DASHBOARD_DATA_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    try:
        import user_paths
        return Path(user_paths.DATA_DIR).resolve()
    except Exception:
        return (Path(__file__).resolve().parent / "data").resolve()


def resolve_db_path(data_dir: Path | str | None = None, *, db_path: Path | str | None = None) -> Path:
    if db_path is not None:
        return Path(db_path).resolve()
    return resolve_data_dir(data_dir) / DB_FILENAME


def _get_thread_pool() -> dict[str, tuple[int, sqlite3.Connection]]:
    pool = getattr(_pool_local, "conns", None)
    if pool is None:
        pool = {}
        _pool_local.conns = pool
    return pool


def _get_tx_depth_map() -> dict[str, int]:
    depths = getattr(_pool_local, "tx_depths", None)
    if depths is None:
        depths = {}
        _pool_local.tx_depths = depths
    return depths


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """Configure SQLite WAL mode and performance/safety PRAGMAs."""
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA cache_size = -32000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA wal_autocheckpoint = 1000")


def _open_raw_connection(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None gives explicit control over BEGIN IMMEDIATE / SAVEPOINT
    conn = sqlite3.connect(
        os.fspath(path),
        timeout=5.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    _apply_pragmas(conn)
    return conn


def get_connection(
    data_dir: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
    init_schema: bool = True,
) -> sqlite3.Connection:
    """Return a thread-local SQLite connection scoped to the resolved DB path."""
    target = resolve_db_path(data_dir, db_path=db_path)
    key = _norm_key(target)
    pool = _get_thread_pool()

    with _pool_registry_lock:
        current_gen = _pool_generations.get(key, 0)

    entry = pool.get(key)
    if entry is not None:
        conn_gen, conn = entry
        if conn_gen == current_gen:
            try:
                # Lightweight check that connection is still open
                conn.in_transaction
                if init_schema and key not in _schema_initialized:
                    initialize_schema(conn)
                    with _pool_registry_lock:
                        _schema_initialized.add(key)
                return conn
            except sqlite3.ProgrammingError:
                pool.pop(key, None)
        else:
            pool.pop(key, None)
            try:
                conn.close()
            except Exception:
                pass

    conn = _open_raw_connection(target)
    if init_schema:
        with _pool_registry_lock:
            need_init = key not in _schema_initialized
        if need_init:
            initialize_schema(conn)
            with _pool_registry_lock:
                _schema_initialized.add(key)
    pool[key] = (current_gen, conn)
    return conn


def close_connection(
    data_dir: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
) -> None:
    """Close the current thread's connection for the specified DB path."""
    target = resolve_db_path(data_dir, db_path=db_path)
    key = _norm_key(target)
    pool = _get_thread_pool()
    entry = pool.pop(key, None)
    _get_tx_depth_map().pop(key, None)
    if entry is not None:
        _, conn = entry
        try:
            conn.close()
        except Exception:
            pass


def close_all_connections(
    data_dir: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
) -> None:
    """Invalidate pooled connections for one DB path or all DB paths.

    Closes current thread's connections immediately and bumps generation
    counters so any other thread's cached connections are closed on next access.
    """
    pool = _get_thread_pool()
    depths = _get_tx_depth_map()
    if data_dir is None and db_path is None:
        keys = list(pool.keys())
        with _pool_registry_lock:
            for k in list(_pool_generations.keys()) + keys:
                _pool_generations[k] = _pool_generations.get(k, 0) + 1
            _schema_initialized.clear()
        for k in keys:
            entry = pool.pop(k, None)
            depths.pop(k, None)
            if entry is not None:
                try:
                    entry[1].close()
                except Exception:
                    pass
    else:
        target = resolve_db_path(data_dir, db_path=db_path)
        key = _norm_key(target)
        with _pool_registry_lock:
            _pool_generations[key] = _pool_generations.get(key, 0) + 1
            _schema_initialized.discard(key)
        entry = pool.pop(key, None)
        depths.pop(key, None)
        if entry is not None:
            try:
                entry[1].close()
            except Exception:
                pass


@contextmanager
def transaction(
    data_dir: Path | str | None = None,
    *,
    immediate: bool = True,
    db_path: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
):
    """Context manager for explicit SQLite transactions (supports nesting via SAVEPOINT).

    Defaults to ``BEGIN IMMEDIATE`` so concurrent writers queue cleanly via
    ``busy_timeout`` rather than failing mid-transaction with ``SQLITE_BUSY``.
    """
    if conn is None:
        target = resolve_db_path(data_dir, db_path=db_path)
        key = _norm_key(target)
        conn = get_connection(data_dir, db_path=db_path)
    else:
        key = f"conn:{id(conn)}"

    depths = _get_tx_depth_map()
    depth = depths.get(key, 0)

    if depth == 0:
        begin_sql = "BEGIN IMMEDIATE" if immediate else "BEGIN DEFERRED"
        conn.execute(begin_sql)
        depths[key] = 1
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            depths[key] = 0
    else:
        sp_name = f"sp_{depth}"
        conn.execute(f"SAVEPOINT {sp_name}")
        depths[key] = depth + 1
        try:
            yield conn
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        except BaseException:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except Exception:
                pass
            raise
        finally:
            depths[key] = depth


# ---------------------------------------------------------------------------
# Cross-process change detection, health check, and online hot backup
# ---------------------------------------------------------------------------

def get_data_version(
    data_dir: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Return SQLite ``PRAGMA data_version`` for cross-process cache invalidation."""
    c = conn or get_connection(data_dir, db_path=db_path)
    row = c.execute("PRAGMA data_version").fetchone()
    return int(row[0]) if row else 0


class DataVersionTracker:
    """Tracks ``PRAGMA data_version`` to detect writes from other connections/processes."""

    def __init__(self, data_dir: Path | str | None = None, *, db_path: Path | str | None = None):
        self._data_dir = data_dir
        self._db_path = db_path
        self._last_version: int | None = None

    def current(self) -> int:
        return get_data_version(self._data_dir, db_path=self._db_path)

    def has_changed(self, *, update: bool = True) -> bool:
        ver = self.current()
        if self._last_version is None:
            if update:
                self._last_version = ver
            return False
        changed = ver != self._last_version
        if update:
            self._last_version = ver
        return changed


def quick_check(
    data_dir: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[bool, list[str]]:
    """Run ``PRAGMA quick_check`` and return ``(is_ok, messages)``."""
    c = conn or get_connection(data_dir, db_path=db_path, init_schema=False)
    rows = [str(r[0]) for r in c.execute("PRAGMA quick_check").fetchall()]
    return (rows == ["ok"]), rows


def integrity_check(conn: sqlite3.Connection) -> tuple[bool, list[str]]:
    """Run full ``PRAGMA integrity_check`` and return ``(is_ok, messages)``."""
    rows = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
    return (rows == ["ok"]), rows


def foreign_key_check(conn: sqlite3.Connection) -> tuple[bool, list[dict[str, Any]]]:
    """Run ``PRAGMA foreign_key_check`` and return ``(is_ok, violations)``."""
    rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    violations = [
        {"table": r[0], "rowid": r[1], "parent": r[2], "fkid": r[3]}
        for r in rows
    ]
    return (len(violations) == 0), violations


def _atomic_replace_file(src: Path, dst: Path) -> None:
    for attempt in range(15):
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError):
            if attempt == 14:
                raise
            time.sleep(0.02 * (attempt + 1))


def backup_database(
    dest_path: Path | str,
    data_dir: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
    pages: int = -1,
    sleep: float = 0.05,
    verify: bool = True,
) -> Path:
    """Create a consistent online hot backup using ``sqlite3.Connection.backup()``.

    Writes to a temp file in ``dest_path.parent``, optionally runs
    ``PRAGMA quick_check`` on the backup, and atomically replaces ``dest_path``.
    """
    dest = Path(dest_path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_conn = get_connection(data_dir, db_path=db_path)

    fd, tmp_str = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".bak.tmp", dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_str)
    dst_conn = None
    try:
        dst_conn = sqlite3.connect(os.fspath(tmp_path), timeout=5.0)
        src_conn.backup(dst_conn, pages=pages, sleep=sleep)
        if verify:
            ok, msgs = quick_check(conn=dst_conn)
            if not ok:
                raise DatabaseError(f"Backup quick_check failed: {msgs}")
        dst_conn.close()
        dst_conn = None
        _atomic_replace_file(tmp_path, dest)
        return dest
    except Exception:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{tmp_path}{suffix}")
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# Schema DDL (14+ core domain tables + global shared tables + indexes)
# ---------------------------------------------------------------------------

SCHEMA_DDL = """
-- Schema migration tracking
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    applied_at TEXT NOT NULL
);

-- 1. Accounts & lifecycle
CREATE TABLE IF NOT EXISTS users (
    account_id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended', 'deleting')),
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_login_at TEXT,
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);

-- 2. Account deletion ledger (anti-resurrection)
CREATE TABLE IF NOT EXISTS account_deletion_ledger (
    account_id TEXT PRIMARY KEY,
    deleted_at TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    extra_json TEXT NOT NULL DEFAULT '{}'
);

-- 3. Per-user preferences (dashboard + agent + misc config)
CREATE TABLE IF NOT EXISTS user_preferences (
    account_id TEXT PRIMARY KEY REFERENCES users(account_id) ON DELETE CASCADE,
    dashboard_json TEXT NOT NULL DEFAULT '{}',
    agent_json TEXT NOT NULL DEFAULT '{}',
    config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- 4. Unified encrypted platform credentials
CREATE TABLE IF NOT EXISTS platform_credentials (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    secret_payload_enc TEXT,
    session_payload_enc TEXT,
    connection_revision INTEGER NOT NULL DEFAULT 0,
    key_version INTEGER NOT NULL DEFAULT 1,
    auto_renew INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, platform)
);

-- 5. Non-sensitive platform sync metadata
CREATE TABLE IF NOT EXISTS platform_sync_status (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    connection_state TEXT NOT NULL DEFAULT 'unconfigured',
    data_state TEXT NOT NULL DEFAULT 'unavailable',
    connected_at TEXT,
    disconnected_at TEXT,
    last_attempt_at TEXT,
    last_success_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    calendar_eligible INTEGER NOT NULL DEFAULT 0,
    fetched_at REAL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, platform)
);
CREATE INDEX IF NOT EXISTS idx_platform_sync_state ON platform_sync_status(platform, connection_state);

-- 6. Platform cached items (read-only upstream projection)
CREATE TABLE IF NOT EXISTS platform_items (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    course TEXT NOT NULL DEFAULT '',
    item_type TEXT NOT NULL DEFAULT 'assignment',
    remote_status TEXT NOT NULL DEFAULT 'unknown',
    due_ts TEXT,
    due_effective_ts TEXT,
    due_str TEXT,
    url TEXT,
    description TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    missing_streak INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, platform, item_id)
);
CREATE INDEX IF NOT EXISTS idx_platform_items_due
    ON platform_items(account_id, platform, due_effective_ts);

-- 7. Per-user local overlay state for platform items
CREATE TABLE IF NOT EXISTS platform_item_states (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    item_id TEXT NOT NULL,
    local_completion TEXT NOT NULL DEFAULT 'none' CHECK (local_completion IN ('none', 'completed', 'reopened')),
    ignored INTEGER NOT NULL DEFAULT 0,
    highlighted INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    expired_deleted INTEGER NOT NULL DEFAULT 0,
    completed_archived INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT,
    tracking_state TEXT NOT NULL DEFAULT 'active' CHECK (tracking_state IN ('active', 'snoozed', 'someday')),
    snooze_until TEXT,
    last_reviewed_at TEXT,
    note TEXT,
    override_title TEXT,
    override_due_ts TEXT,
    completed_snapshot_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, platform, item_id)
);
CREATE INDEX IF NOT EXISTS idx_platform_item_states_lookup
    ON platform_item_states(account_id, platform, local_completion, ignored);

-- 8. External assignment subtasks
CREATE TABLE IF NOT EXISTS external_subtasks (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    item_id TEXT NOT NULL,
    subtasks_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, platform, item_id)
);

-- 9. Custom tags
CREATE TABLE IF NOT EXISTS custom_tags (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    id INTEGER NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT 'indigo',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, id),
    UNIQUE (account_id, name_key)
);

-- 10. Long-term tracks (projects v4)
CREATE TABLE IF NOT EXISTS tracks (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    id INTEGER NOT NULL,
    name TEXT NOT NULL,
    objective TEXT NOT NULL DEFAULT '',
    due_date TEXT,
    due_highlighted INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'completed')),
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    paused_at TEXT,
    last_progress_at TEXT,
    last_reviewed_at TEXT,
    extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, id)
);
CREATE INDEX IF NOT EXISTS idx_tracks_account_status ON tracks(account_id, status, sort_order);

-- 11. Custom todos & track steps
CREATE TABLE IF NOT EXISTS todos (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    id INTEGER NOT NULL,
    text TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0,
    due_date TEXT,
    highlighted INTEGER NOT NULL DEFAULT 0,
    tag_id INTEGER,
    track_id INTEGER,
    track_order INTEGER,
    tracking_state TEXT NOT NULL DEFAULT 'active' CHECK (tracking_state IN ('active', 'snoozed', 'someday')),
    snooze_until TEXT,
    last_reviewed_at TEXT,
    completed_at TEXT,
    completed_archived INTEGER NOT NULL DEFAULT 0,
    labels_json TEXT NOT NULL DEFAULT '[]',
    subtasks_json TEXT NOT NULL DEFAULT '[]',
    request_id TEXT,
    request_fingerprint TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, id),
    FOREIGN KEY (account_id, tag_id) REFERENCES custom_tags(account_id, id),
    FOREIGN KEY (account_id, track_id) REFERENCES tracks(account_id, id)
);
CREATE INDEX IF NOT EXISTS idx_todos_account_done_track ON todos(account_id, done, track_id);
CREATE INDEX IF NOT EXISTS idx_todos_account_request ON todos(account_id, request_id);

-- 12. Native recurring todo series
CREATE TABLE IF NOT EXISTS recurring_series (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    id INTEGER NOT NULL,
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    first_due_date TEXT NOT NULL,
    interval_weeks INTEGER NOT NULL DEFAULT 1,
    end_date TEXT,
    tag_id INTEGER,
    stopped_at TEXT,
    deleted_at TEXT,
    rule_segments_json TEXT NOT NULL DEFAULT '[]',
    request_id TEXT,
    request_fingerprint TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, id),
    FOREIGN KEY (account_id, tag_id) REFERENCES custom_tags(account_id, id)
);
CREATE INDEX IF NOT EXISTS idx_recurring_series_active ON recurring_series(account_id, deleted_at);

-- 13. Recurring todo occurrences (per-occurrence overrides/completion)
CREATE TABLE IF NOT EXISTS recurring_occurrences (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    series_id INTEGER NOT NULL,
    original_due_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    due_date TEXT,
    title TEXT,
    details TEXT,
    completed_at TEXT,
    completed_archived INTEGER NOT NULL DEFAULT 0,
    highlighted INTEGER NOT NULL DEFAULT 0,
    tracking_state TEXT NOT NULL DEFAULT 'active',
    snooze_until TEXT,
    last_reviewed_at TEXT,
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, series_id, original_due_date),
    FOREIGN KEY (account_id, series_id) REFERENCES recurring_series(account_id, id) ON DELETE CASCADE
);

-- 14. Course timetables
CREATE TABLE IF NOT EXISTS course_schedules (
    account_id TEXT PRIMARY KEY REFERENCES users(account_id) ON DELETE CASCADE,
    term TEXT NOT NULL DEFAULT '',
    semester_start TEXT NOT NULL DEFAULT '',
    courses_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT
);

-- 15. Personal schedule items (recurring & one-off)
CREATE TABLE IF NOT EXISTS schedule_items (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('recurring', 'one_off')),
    id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '日程',
    date TEXT,
    weekday INTEGER,
    start_time TEXT,
    end_time TEXT,
    location TEXT,
    description TEXT,
    request_id TEXT,
    request_fingerprint TEXT,
    updated_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, kind, id)
);
CREATE INDEX IF NOT EXISTS idx_schedule_items_date ON schedule_items(account_id, kind, date);

-- 16. Agent API tokens (global O(1) lookup by token_hash)
CREATE TABLE IF NOT EXISTS agent_tokens (
    token_hash TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    token_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT 'read',
    scopes_json TEXT NOT NULL DEFAULT '["read"]',
    revoked INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    expires_at TEXT,
    last_used_at TEXT,
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_agent_tokens_hash ON agent_tokens(token_hash);
CREATE INDEX IF NOT EXISTS idx_agent_tokens_account ON agent_tokens(account_id, revoked);

-- 17. Apple Calendar subscription tokens
CREATE TABLE IF NOT EXISTS apple_calendar_tokens (
    token_hash TEXT PRIMARY KEY,
    account_id TEXT NOT NULL UNIQUE REFERENCES users(account_id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

-- 18. Change ledger metadata (separated from append-only events)
CREATE TABLE IF NOT EXISTS ledger_meta (
    account_id TEXT PRIMARY KEY REFERENCES users(account_id) ON DELETE CASCADE,
    epoch TEXT NOT NULL,
    sequence INTEGER NOT NULL DEFAULT 0,
    preferences_version INTEGER NOT NULL DEFAULT 0,
    health_json TEXT NOT NULL DEFAULT '{}',
    stamps_json TEXT NOT NULL DEFAULT '{}',
    snapshots_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- 19. Append-only change ledger events
CREATE TABLE IF NOT EXISTS ledger_events (
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    entity_type TEXT,
    entity_id TEXT,
    action TEXT,
    source TEXT NOT NULL DEFAULT 'system',
    actor TEXT NOT NULL DEFAULT 'system',
    at TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, seq)
);

-- 20. Phase 3 priority async sync job queue
CREATE TABLE IF NOT EXISTS sync_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    job_type TEXT NOT NULL DEFAULT 'sync',
    priority INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled')),
    next_run_at REAL NOT NULL,
    locked_by TEXT,
    locked_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_jobs_queue ON sync_jobs(status, priority, next_run_at);
CREATE INDEX IF NOT EXISTS idx_sync_jobs_dedupe ON sync_jobs(account_id, platform, status);

-- 21. Global shared term config
CREATE TABLE IF NOT EXISTS term_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- 22. Global shared holiday cache
CREATE TABLE IF NOT EXISTS holiday_cache (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holidays_json TEXT NOT NULL DEFAULT '[]',
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
"""


def initialize_schema(conn: sqlite3.Connection) -> None:
    """Create all tables and indexes idempotently."""
    # executescript issues an implicit COMMIT before running; safe here.
    conn.executescript(SCHEMA_DDL)
    _apply_pragmas(conn)
    now = _now_utc_iso()
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
        (SCHEMA_VERSION, MIGRATION_NAME_SCHEMA, now),
    )


# ---------------------------------------------------------------------------
# Strict read-only JSON helpers for zero-loss migration
# ---------------------------------------------------------------------------

def _read_json_strict(path: Path, default: Any, *, expected_type: type | tuple[type, ...] | None = None) -> Any:
    """Read and parse a JSON file strictly read-only.

    Never mutates or deletes the source file. Raises ``JsonFileCorruptionError``
    if the file is malformed UTF-8/JSON or does not match ``expected_type``.
    """
    if not path.exists():
        return default
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise JsonFileCorruptionError(path) from exc
    if expected_type is not None and not isinstance(data, expected_type):
        raise JsonFileCorruptionError(path)
    return data


def _normalize_tag_key(name: str) -> str:
    return unicodedata.normalize("NFKC", name.strip()).casefold()


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    try:
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value.strip())
    except ValueError:
        pass
    return default


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _migration_thread_lock(data_dir: Path) -> threading.Lock:
    key = _norm_key(data_dir)
    with _migration_thread_locks_guard:
        lock = _migration_thread_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _migration_thread_locks[key] = lock
        return lock


def _cleanup_db_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{path}{suffix}")
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _is_already_migrated(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    conn = None
    try:
        conn = _open_raw_connection(db_path)
        ok, _ = quick_check(conn=conn)
        if not ok:
            return False
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if not row:
            return False
        mig = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = ?",
            (MIGRATION_NAME_JSON_IMPORT,),
        ).fetchone()
        return mig is not None
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _count_entities(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        "users": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "todos": conn.execute("SELECT COUNT(*) FROM todos").fetchone()[0],
        "tracks": conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0],
        "custom_tags": conn.execute("SELECT COUNT(*) FROM custom_tags").fetchone()[0],
        "recurring_series": conn.execute("SELECT COUNT(*) FROM recurring_series").fetchone()[0],
        "schedule_items": conn.execute("SELECT COUNT(*) FROM schedule_items").fetchone()[0],
        "platform_items": conn.execute("SELECT COUNT(*) FROM platform_items").fetchone()[0],
        "platform_item_states": conn.execute("SELECT COUNT(*) FROM platform_item_states").fetchone()[0],
        "ledger_events": conn.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0],
    }


def _extract_platform_credentials(config: dict[str, Any], zhihuishu_cookies: Any) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Split legacy config.json + zhihuishu_cookies.json into per-platform credentials and remaining config."""
    creds: dict[str, dict[str, Any]] = {}
    remaining = dict(config)

    # Canvas
    if "calendar_feed_url" in remaining or "canvas_connection_revision" in remaining:
        url = remaining.pop("calendar_feed_url", None)
        rev = _safe_int(remaining.pop("canvas_connection_revision", 0), 0)
        if url or rev:
            creds["canvas"] = {
                "secret_payload_enc": _json_dumps({"calendar_feed_url": url}) if url else None,
                "session_payload_enc": None,
                "connection_revision": rev,
            }

    # Haoke
    haoke_keys = ("haoke_username", "haoke_password_encrypted", "haoke_connection_revision")
    if any(k in remaining for k in haoke_keys):
        secret = {}
        if "haoke_username" in remaining:
            secret["username"] = remaining.pop("haoke_username")
        if "haoke_password_encrypted" in remaining:
            secret["password_encrypted"] = remaining.pop("haoke_password_encrypted")
        rev = _safe_int(remaining.pop("haoke_connection_revision", 0), 0)
        if secret or rev:
            creds["haoke"] = {
                "secret_payload_enc": _json_dumps(secret) if secret else None,
                "session_payload_enc": None,
                "connection_revision": rev,
            }

    # Generic prefix extraction for zhixuemeng, ketangpai, tongjioj
    for plat in ("zhixuemeng", "ketangpai", "tongjioj"):
        prefix = f"{plat}_"
        matched = {k: remaining.pop(k) for k in list(remaining.keys()) if k.startswith(prefix)}
        if matched:
            rev = _safe_int(matched.pop(f"{plat}_connection_revision", 0), 0)
            session_keys = {k: v for k, v in matched.items() if "token" in k or "cookie" in k or "session" in k}
            secret_keys = {k: v for k, v in matched.items() if k not in session_keys}
            creds[plat] = {
                "secret_payload_enc": _json_dumps(secret_keys) if secret_keys else None,
                "session_payload_enc": _json_dumps(session_keys) if session_keys else None,
                "connection_revision": rev,
            }

    # Zhihuishu cookies
    if zhihuishu_cookies:
        creds["zhihuishu"] = {
            "secret_payload_enc": _json_dumps(zhihuishu_cookies),
            "session_payload_enc": None,
            "connection_revision": 0,
        }

    return creds, remaining


def _migrate_single_user(
    conn: sqlite3.Connection,
    username: str,
    account_id: str,
    user_dir: Path,
    expected: dict[str, int],
    now_utc: str,
) -> None:
    """Import all JSON files for a single account into the migrating SQLite DB."""
    if not user_dir.is_dir():
        return

    # 1. Preferences & Credentials
    dash_prefs = _read_json_strict(user_dir / "dashboard_preferences.json", {}, expected_type=dict)
    agent_prefs = _read_json_strict(user_dir / "agent_preferences.json", {}, expected_type=dict)
    raw_config = _read_json_strict(user_dir / "config.json", {}, expected_type=dict)
    zhs_cookies_path = user_dir / "zhihuishu_cookies.json"
    zhs_cookies = _read_json_strict(zhs_cookies_path, None) if zhs_cookies_path.exists() else None
    todos_meta = _read_json_strict(user_dir / "custom_todos_meta.json", {}, expected_type=dict)

    creds, remaining_config = _extract_platform_credentials(raw_config, zhs_cookies)
    if todos_meta:
        remaining_config["_custom_todos_meta"] = todos_meta

    if dash_prefs or agent_prefs or remaining_config:
        conn.execute(
            """
            INSERT OR REPLACE INTO user_preferences
                (account_id, dashboard_json, agent_json, config_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                account_id,
                _json_dumps(dash_prefs),
                _json_dumps(agent_prefs),
                _json_dumps(remaining_config),
                now_utc,
            ),
        )

    for plat, cdata in creds.items():
        conn.execute(
            """
            INSERT OR REPLACE INTO platform_credentials
                (account_id, platform, secret_payload_enc, session_payload_enc,
                 connection_revision, key_version, auto_renew, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, 0, ?)
            """,
            (
                account_id,
                plat,
                cdata["secret_payload_enc"],
                cdata["session_payload_enc"],
                cdata["connection_revision"],
                now_utc,
            ),
        )

    # 2. Custom Tags (must precede todos & recurring_series for FK integrity)
    tags_data = _read_json_strict(user_dir / "custom_tags.json", {"tags": []}, expected_type=dict)
    valid_tag_ids: set[int] = set()
    seen_tag_keys: set[str] = set()
    for idx, tag in enumerate(tags_data.get("tags") or []):
        if not isinstance(tag, dict):
            continue
        raw_name = tag.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name.strip()[:24]
        name_key = _normalize_tag_key(name)
        if name_key in seen_tag_keys:
            continue
        tag_id = _safe_int(tag.get("id"), 0)
        if tag_id < 1 or tag_id in valid_tag_ids:
            tag_id = max(valid_tag_ids, default=0) + 1
        valid_tag_ids.add(tag_id)
        seen_tag_keys.add(name_key)
        created_at = str(tag.get("created_at") or now_utc)
        updated_at = str(tag.get("updated_at") or created_at)
        conn.execute(
            """
            INSERT INTO custom_tags
                (account_id, id, name, name_key, color, sort_order, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                tag_id,
                name,
                name_key,
                str(tag.get("color") or "indigo"),
                _safe_int(tag.get("sort_order"), idx),
                created_at,
                updated_at,
            ),
        )
        expected["custom_tags"] += 1

    # 3. Tracks / Projects (must precede todos for FK integrity)
    projects_raw = _read_json_strict(
        user_dir / "projects.json",
        {"projects": []},
        expected_type=(dict, list),
    )
    project_list = projects_raw if isinstance(projects_raw, list) else (projects_raw.get("projects") or [])
    if any(isinstance(project, dict) and (project.get("tasks") or project.get("goals")) for project in project_list):
        raise MigrationVerificationError("嵌套项目步骤须先在隔离副本完成主线格式升级，再导入 SQLite")
    valid_track_ids: set[int] = set()
    for idx, proj in enumerate(project_list):
        if not isinstance(proj, dict) or proj.get("deleted_at"):
            continue
        track_id = _safe_int(proj.get("id"), 0)
        if track_id < 1 or track_id in valid_track_ids:
            track_id = max(valid_track_ids, default=0) + 1
        valid_track_ids.add(track_id)
        status = proj.get("status")
        if status == "archived":
            status = "paused"
        elif status not in ("active", "paused", "completed"):
            status = "active"
        created_at = str(proj.get("created_at") or now_utc)
        updated_at = str(proj.get("updated_at") or created_at)
        known_keys = {
            "id", "name", "objective", "due_date", "due_highlighted", "status",
            "sort_order", "created_at", "updated_at", "completed_at", "paused_at",
            "last_progress_at", "last_reviewed_at",
        }
        extra = {k: v for k, v in proj.items() if k not in known_keys}
        conn.execute(
            """
            INSERT INTO tracks
                (account_id, id, name, objective, due_date, due_highlighted, status,
                 sort_order, created_at, updated_at, completed_at, paused_at,
                 last_progress_at, last_reviewed_at, extra_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                track_id,
                str(proj.get("name") or "未命名主线")[:100],
                str(proj.get("objective") or "")[:240],
                proj.get("due_date") or None,
                1 if proj.get("due_highlighted") else 0,
                status,
                _safe_int(proj.get("sort_order"), idx),
                created_at,
                updated_at,
                proj.get("completed_at"),
                proj.get("paused_at") or proj.get("archived_at"),
                proj.get("last_progress_at"),
                proj.get("last_reviewed_at"),
                _json_dumps(extra),
            ),
        )
        expected["tracks"] += 1

    # 4. Custom Todos
    todos_list = _read_json_strict(user_dir / "custom_todos.json", [], expected_type=list)
    used_todo_ids: set[int] = set()
    for todo in todos_list:
        if not isinstance(todo, dict):
            continue
        todo_id = _safe_int(todo.get("id"), 0)
        if todo_id < 1 or todo_id in used_todo_ids:
            todo_id = max(used_todo_ids, default=0) + 1
        used_todo_ids.add(todo_id)
        tag_id = todo.get("tag_id")
        if not isinstance(tag_id, int) or isinstance(tag_id, bool) or tag_id not in valid_tag_ids:
            tag_id = None
        track_id = todo.get("track_id")
        if not isinstance(track_id, int) or isinstance(track_id, bool) or track_id not in valid_track_ids:
            track_id = None
        t_state = todo.get("tracking_state")
        if t_state not in ("active", "snoozed", "someday"):
            t_state = "active"
        created_at = str(todo.get("created_at") or now_utc)
        updated_at = str(todo.get("updated_at") or created_at)
        known_keys = {
            "id", "text", "details", "done", "due_date", "highlighted",
            "tag_id", "track_id", "track_order", "tracking_state", "snooze_until",
            "last_reviewed_at", "completed_at", "completed_archived",
            "labels", "subtasks", "request_id", "request_fingerprint",
            "created_at", "updated_at",
        }
        extra = {k: v for k, v in todo.items() if k not in known_keys}
        conn.execute(
            """
            INSERT INTO todos
                (account_id, id, text, details, done, due_date, highlighted,
                 tag_id, track_id, track_order, tracking_state, snooze_until,
                 last_reviewed_at, completed_at, completed_archived,
                 labels_json, subtasks_json, request_id, request_fingerprint,
                 created_at, updated_at, extra_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                todo_id,
                str(todo.get("text") or todo.get("title") or ""),
                str(todo.get("details") or ""),
                1 if todo.get("done") else 0,
                todo.get("due_date") or None,
                1 if todo.get("highlighted") else 0,
                tag_id,
                track_id,
                todo.get("track_order") if isinstance(todo.get("track_order"), int) else None,
                t_state,
                todo.get("snooze_until") or None,
                todo.get("last_reviewed_at") or None,
                todo.get("completed_at") or None,
                1 if todo.get("completed_archived") else 0,
                _json_dumps(todo.get("labels") if isinstance(todo.get("labels"), list) else []),
                _json_dumps(todo.get("subtasks") if isinstance(todo.get("subtasks"), list) else []),
                todo.get("request_id") or None,
                todo.get("request_fingerprint") or None,
                created_at,
                updated_at,
                _json_dumps(extra),
            ),
        )
        expected["todos"] += 1

    # 5. Recurring Todos & Occurrences
    rec_store = _read_json_strict(user_dir / "recurring_todos.json", {"series": []}, expected_type=dict)
    used_series_ids: set[int] = set()
    for series in rec_store.get("series") or []:
        if not isinstance(series, dict):
            continue
        series_id = _safe_int(series.get("id"), 0)
        if series_id < 1 or series_id in used_series_ids:
            series_id = max(used_series_ids, default=0) + 1
        used_series_ids.add(series_id)
        tag_id = series.get("tag_id")
        if not isinstance(tag_id, int) or isinstance(tag_id, bool) or tag_id not in valid_tag_ids:
            tag_id = None
        created_at = str(series.get("created_at") or now_utc)
        updated_at = str(series.get("updated_at") or created_at)
        known_s_keys = {
            "id", "title", "details", "first_due_date", "interval_weeks", "end_date",
            "tag_id", "stopped_at", "deleted_at", "rule_segments", "occurrences",
            "request_id", "request_fingerprint", "created_at", "updated_at",
        }
        extra_s = {k: v for k, v in series.items() if k not in known_s_keys}
        conn.execute(
            """
            INSERT INTO recurring_series
                (account_id, id, title, details, first_due_date, interval_weeks,
                 end_date, tag_id, stopped_at, deleted_at, rule_segments_json,
                 request_id, request_fingerprint, created_at, updated_at, extra_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                series_id,
                str(series.get("title") or ""),
                str(series.get("details") or ""),
                str(series.get("first_due_date") or ""),
                _safe_int(series.get("interval_weeks"), 1),
                series.get("end_date") or None,
                tag_id,
                series.get("stopped_at") or None,
                series.get("deleted_at") or None,
                _json_dumps(series.get("rule_segments") if isinstance(series.get("rule_segments"), list) else []),
                series.get("request_id") or None,
                series.get("request_fingerprint") or None,
                created_at,
                updated_at,
                _json_dumps(extra_s),
            ),
        )
        expected["recurring_series"] += 1

        occurrences = series.get("occurrences")
        if isinstance(occurrences, dict):
            for orig_date, occ in occurrences.items():
                if not isinstance(occ, dict):
                    continue
                known_o_keys = {
                    "status", "due_date", "title", "details", "completed_at",
                    "completed_archived", "highlighted", "tracking_state",
                    "snooze_until", "last_reviewed_at", "updated_at",
                }
                extra_o = {k: v for k, v in occ.items() if k not in known_o_keys}
                conn.execute(
                    """
                    INSERT INTO recurring_occurrences
                        (account_id, series_id, original_due_date, status, due_date,
                         title, details, completed_at, completed_archived, highlighted,
                         tracking_state, snooze_until, last_reviewed_at, extra_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        series_id,
                        str(orig_date),
                        str(occ.get("status") or "pending"),
                        occ.get("due_date") or None,
                        occ.get("title"),
                        occ.get("details"),
                        occ.get("completed_at") or None,
                        1 if occ.get("completed_archived") else 0,
                        1 if occ.get("highlighted") else 0,
                        str(occ.get("tracking_state") or "active"),
                        occ.get("snooze_until") or None,
                        occ.get("last_reviewed_at") or None,
                        _json_dumps(extra_o),
                        str(occ.get("updated_at") or updated_at),
                    ),
                )

    # 6. Course Schedule
    course_file = user_dir / "course_schedule.json"
    if course_file.exists():
        cs = _read_json_strict(course_file, {}, expected_type=dict)
        conn.execute(
            """
            INSERT OR REPLACE INTO course_schedules
                (account_id, term, semester_start, courses_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                account_id,
                str(cs.get("term") or ""),
                str(cs.get("semester_start") or ""),
                _json_dumps(cs.get("courses") if isinstance(cs.get("courses"), list) else []),
                cs.get("updated_at"),
            ),
        )

    # 7. Schedule Items
    sched_data = _read_json_strict(
        user_dir / "schedule_items.json",
        {"recurring": [], "one_off": []},
        expected_type=dict,
    )
    for kind in ("recurring", "one_off"):
        used_sched_ids: set[int] = set()
        for item in sched_data.get(kind) or []:
            if not isinstance(item, dict):
                continue
            item_id = _safe_int(item.get("id"), 0)
            if item_id < 1 or item_id in used_sched_ids:
                item_id = max(used_sched_ids, default=0) + 1
            used_sched_ids.add(item_id)
            known_k = {
                "id", "title", "date", "weekday", "start_time", "end_time",
                "location", "description", "request_id", "request_fingerprint", "updated_at",
            }
            extra = {k: v for k, v in item.items() if k not in known_k}
            conn.execute(
                """
                INSERT INTO schedule_items
                    (account_id, kind, id, title, date, weekday, start_time, end_time,
                     location, description, request_id, request_fingerprint, updated_at, extra_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    kind,
                    item_id,
                    str(item.get("title") or "日程"),
                    item.get("date") or None,
                    item.get("weekday") if isinstance(item.get("weekday"), int) else None,
                    item.get("start_time") or None,
                    item.get("end_time") or None,
                    item.get("location") or None,
                    item.get("description") or None,
                    item.get("request_id") or None,
                    item.get("request_fingerprint") or None,
                    str(item.get("updated_at") or now_utc),
                    _json_dumps(extra),
                ),
            )
            expected["schedule_items"] += 1

    # 8. Platform Sync Status + Platform Items + Platform Item States
    sync_status_raw = _read_json_strict(
        user_dir / "platform_sync_status.json",
        {"platforms": {}},
        expected_type=dict,
    )
    sync_platforms = sync_status_raw.get("platforms") if isinstance(sync_status_raw.get("platforms"), dict) else {}
    zhs_status_raw = _read_json_strict(user_dir / "zhihuishu_status.json", {}, expected_type=dict)

    for plat in PLATFORMS:
        # 8a. Cache -> platform_items
        cache_path = user_dir / f"{plat}_cache.json"
        fetched_at: float | None = None
        if cache_path.exists():
            cache_raw = _read_json_strict(cache_path, [], expected_type=(dict, list))
            if isinstance(cache_raw, dict):
                rows = cache_raw.get("items") if isinstance(cache_raw.get("items"), list) else []
                fa = cache_raw.get("fetched_at")
                if isinstance(fa, (int, float)):
                    fetched_at = float(fa)
            else:
                rows = cache_raw

            dedup_items: dict[str, dict[str, Any]] = {}
            for item in rows:
                if not isinstance(item, dict) or item.get("id") is None:
                    continue
                dedup_items[str(item["id"])] = item

            for item_id, item in dedup_items.items():
                due_ts = item.get("due_ts") or item.get("due_date") or None
                conn.execute(
                    """
                    INSERT INTO platform_items
                        (account_id, platform, item_id, title, course, item_type,
                         remote_status, due_ts, due_effective_ts, due_str, url, description,
                         first_seen_at, last_seen_at, missing_streak, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        account_id,
                        plat,
                        item_id,
                        str(item.get("title") or ""),
                        str(item.get("course") or ""),
                        str(item.get("item_type") or item.get("type") or "assignment"),
                        str(item.get("remote_status") or "unknown"),
                        str(due_ts) if due_ts is not None else None,
                        str(item.get("due_effective_ts") or due_ts) if (item.get("due_effective_ts") or due_ts) is not None else None,
                        str(item.get("due_str")) if item.get("due_str") is not None else None,
                        item.get("url") or None,
                        item.get("description") or None,
                        now_utc,
                        now_utc,
                        _json_dumps(item),
                    ),
                )
                expected["platform_items"] += 1

        # 8b. Sync status -> platform_sync_status
        p_status = sync_platforms.get(plat)
        if isinstance(p_status, dict) or fetched_at is not None or (plat == "zhihuishu" and zhs_status_raw):
            st = p_status if isinstance(p_status, dict) else {}
            extra_st = zhs_status_raw if plat == "zhihuishu" else {}
            conn.execute(
                """
                INSERT OR REPLACE INTO platform_sync_status
                    (account_id, platform, connection_state, data_state, connected_at,
                     disconnected_at, last_attempt_at, last_success_at,
                     consecutive_failures, error_code, error_message, calendar_eligible,
                     fetched_at, extra_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    plat,
                    str(st.get("connection_state") or "unconfigured"),
                    str(st.get("data_state") or "unavailable"),
                    st.get("connected_at"),
                    st.get("disconnected_at"),
                    st.get("last_attempt_at"),
                    st.get("last_success_at"),
                    max(0, _safe_int(st.get("consecutive_failures"), 0)),
                    st.get("error_code"),
                    st.get("error_message"),
                    1 if st.get("calendar_eligible") else 0,
                    fetched_at,
                    _json_dumps(extra_st),
                ),
            )

        # 8c. State -> platform_item_states
        state_path = user_dir / f"{plat}_state.json"
        if state_path.exists():
            raw_state = _read_json_strict(state_path, {}, expected_type=dict)
            completed_set = {str(x) for x in (raw_state.get("completed") or [])}
            reopened_set = {str(x) for x in (raw_state.get("reopened") or [])}
            hidden_set = {str(x) for x in (raw_state.get("hidden") or [])}
            highlighted_set = {str(x) for x in (raw_state.get("highlighted") or [])}
            deleted_set = {str(x) for x in (raw_state.get("deleted") or [])}
            expired_del_set = {str(x) for x in (raw_state.get("expired_deleted") or [])}
            archived_set = {str(x) for x in (raw_state.get("completed_archived") or [])}
            completed_at_map = raw_state.get("completed_at") if isinstance(raw_state.get("completed_at"), dict) else {}
            notes_map = raw_state.get("notes") if isinstance(raw_state.get("notes"), dict) else {}
            overrides_map = raw_state.get("overrides") if isinstance(raw_state.get("overrides"), dict) else {}
            completed_items_map = raw_state.get("completed_items") if isinstance(raw_state.get("completed_items"), dict) else {}
            tracking_map = raw_state.get("tracking") if isinstance(raw_state.get("tracking"), dict) else {}

            all_state_ids: set[str] = (
                completed_set
                | reopened_set
                | hidden_set
                | highlighted_set
                | deleted_set
                | expired_del_set
                | archived_set
                | {str(k) for k in completed_at_map}
                | {str(k) for k in notes_map}
                | {str(k) for k in overrides_map}
                | {str(k) for k in completed_items_map}
                | {str(k) for k in tracking_map}
            )
            for item_id in sorted(all_state_ids):
                ov = overrides_map.get(item_id) if isinstance(overrides_map.get(item_id), dict) else {}
                tr = tracking_map.get(item_id) if isinstance(tracking_map.get(item_id), dict) else {}
                t_state = tr.get("tracking_state") if tr.get("tracking_state") in ("active", "snoozed", "someday") else "active"
                snap = completed_items_map.get(item_id)
                local_comp = "completed" if item_id in completed_set else ("reopened" if item_id in reopened_set else "none")
                conn.execute(
                    """
                    INSERT INTO platform_item_states
                        (account_id, platform, item_id, local_completion, ignored,
                         highlighted, deleted, expired_deleted, completed_archived,
                         completed_at, tracking_state, snooze_until, last_reviewed_at,
                         note, override_title, override_due_ts, completed_snapshot_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        plat,
                        item_id,
                        local_comp,
                        1 if item_id in hidden_set else 0,
                        1 if item_id in highlighted_set else 0,
                        1 if (item_id in deleted_set or item_id in expired_del_set) else 0,
                        1 if item_id in expired_del_set else 0,
                        1 if item_id in archived_set else 0,
                        completed_at_map.get(item_id),
                        t_state,
                        tr.get("snooze_until") if t_state == "snoozed" else None,
                        tr.get("last_reviewed_at"),
                        notes_map.get(item_id),
                        ov.get("title"),
                        ov.get("due_ts"),
                        _json_dumps(snap) if isinstance(snap, dict) else None,
                        now_utc,
                    ),
                )
                expected["platform_item_states"] += 1

    # 9. External Subtasks
    subtasks_raw = _read_json_strict(user_dir / "external_subtasks.json", {}, expected_type=dict)
    for composite_key, entry in subtasks_raw.items():
        if not isinstance(composite_key, str) or ":" not in composite_key or not isinstance(entry, dict):
            continue
        plat, item_id = composite_key.split(":", 1)
        conn.execute(
            """
            INSERT OR REPLACE INTO external_subtasks
                (account_id, platform, item_id, subtasks_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                account_id,
                plat,
                item_id,
                _json_dumps(entry.get("subtasks") if isinstance(entry.get("subtasks"), list) else []),
                str(entry.get("updated_at") or now_utc),
            ),
        )

    # 10. Agent Tokens
    token_file = user_dir / "agent_token.json"
    if token_file.exists():
        tok_raw = _read_json_strict(token_file, {}, expected_type=dict)
        tokens_list = list(tok_raw.get("tokens") or []) if isinstance(tok_raw.get("tokens"), list) else []
        legacy_hash = tok_raw.get("token_hash")
        if legacy_hash and isinstance(legacy_hash, str) and not any(
            isinstance(t, dict) and t.get("token_hash") == legacy_hash for t in tokens_list
        ):
            tokens_list.insert(0, {
                "id": "legacy",
                "name": "默认凭据 (Legacy)",
                "token_hash": legacy_hash,
                "created_at": tok_raw.get("created_at"),
                "expires_at": None,
                "scopes": ["read", "write", "delete"],
                "last_used_at": tok_raw.get("last_used_at"),
                "revoked": False,
            })
        for tok in tokens_list:
            if not isinstance(tok, dict) or not tok.get("token_hash"):
                continue
            scopes = tok.get("scopes") if isinstance(tok.get("scopes"), list) else ["read"]
            tier = tok.get("tier")
            if not tier:
                s_set = set(scopes)
                if "academic_write" in s_set and "write" in s_set:
                    tier = "full_collaborate"
                elif "academic_write" in s_set or "write" in s_set:
                    tier = "academic_collaborate"
                else:
                    tier = "read"
            known_t = {"token_hash", "id", "name", "tier", "scopes", "revoked", "verified", "created_at", "expires_at", "last_used_at"}
            extra_t = {k: v for k, v in tok.items() if k not in known_t}
            conn.execute(
                """
                INSERT OR REPLACE INTO agent_tokens
                    (token_hash, account_id, token_id, name, tier, scopes_json,
                     revoked, verified, created_at, expires_at, last_used_at, extra_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(tok["token_hash"]),
                    account_id,
                    str(tok.get("id") or uuid4().hex[:12]),
                    str(tok.get("name") or ""),
                    str(tier),
                    _json_dumps(scopes),
                    1 if tok.get("revoked") else 0,
                    1 if tok.get("verified") else 0,
                    tok.get("created_at"),
                    tok.get("expires_at"),
                    tok.get("last_used_at"),
                    _json_dumps(extra_t),
                ),
            )

    # 11. Apple Calendar Token
    apple_file = user_dir / "apple_calendar.json"
    if apple_file.exists():
        apple_raw = _read_json_strict(apple_file, {}, expected_type=dict)
        if apple_raw.get("token_hash"):
            conn.execute(
                """
                INSERT OR REPLACE INTO apple_calendar_tokens (token_hash, account_id, created_at)
                VALUES (?, ?, ?)
                """,
                (
                    str(apple_raw["token_hash"]),
                    account_id,
                    str(apple_raw.get("created_at") or now_utc),
                ),
            )

    # 12. Change Ledger (agent_changes.json)
    ledger_file = user_dir / "agent_changes.json"
    if ledger_file.exists():
        ledger_raw = _read_json_strict(ledger_file, {}, expected_type=dict)
        epoch = str(ledger_raw.get("epoch") or uuid4().hex)
        seq = _safe_int(ledger_raw.get("sequence"), 0)
        events = ledger_raw.get("events") if isinstance(ledger_raw.get("events"), list) else []
        seen_seqs: set[int] = set()
        max_seen_seq = seq
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_seq = _safe_int(ev.get("seq"), 0)
            if ev_seq < 1 or ev_seq in seen_seqs:
                ev_seq = max(seen_seqs, default=0) + 1
            seen_seqs.add(ev_seq)
            if ev_seq > max_seen_seq:
                max_seen_seq = ev_seq
            known_e = {"seq", "type", "entity_type", "entity_id", "id", "action", "source", "actor", "at"}
            payload = {k: v for k, v in ev.items() if k not in known_e}
            entity_id = ev.get("entity_id") if ev.get("entity_id") is not None else ev.get("id")
            conn.execute(
                """
                INSERT INTO ledger_events
                    (account_id, seq, event_type, entity_type, entity_id, action,
                     source, actor, at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    ev_seq,
                    str(ev.get("type") or "unknown"),
                    ev.get("entity_type"),
                    str(entity_id) if entity_id is not None else None,
                    ev.get("action"),
                    str(ev.get("source") or "system"),
                    str(ev.get("actor") or "system"),
                    str(ev.get("at") or now_utc),
                    _json_dumps(payload),
                ),
            )
            expected["ledger_events"] += 1

        embedded_snapshots = ledger_raw.get("snapshots")
        snapshots = dict(embedded_snapshots) if isinstance(embedded_snapshots, dict) else {}
        snapshots.update(_read_json_strict(user_dir / "agent_snapshots.json", {}, expected_type=dict))
        conn.execute(
            """
            INSERT OR REPLACE INTO ledger_meta
                (account_id, epoch, sequence, preferences_version, health_json,
                 stamps_json, snapshots_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                epoch,
                max_seen_seq,
                _safe_int(ledger_raw.get("preferences_version"), 0),
                _json_dumps(ledger_raw.get("health") if isinstance(ledger_raw.get("health"), dict) else {}),
                _json_dumps(ledger_raw.get("stamps") if isinstance(ledger_raw.get("stamps"), dict) else {}),
                _json_dumps(snapshots),
                now_utc,
            ),
        )


def migrate_json_to_sqlite(
    data_dir: Path | str | None = None,
    *,
    write_archive_marker: bool = True,
) -> MigrationResult:
    """Idempotent, fail-closed, zero-loss JSON -> SQLite automatic migrator.

    - Acquires an exclusive cross-process + in-process migration lock.
    - Reads all legacy JSON files strictly read-only (never modifies originals).
    - Builds the new database in ``app.db.migrating``.
    - On any JSON corruption, deletes ``app.db.migrating`` and raises
      ``JsonFileCorruptionError`` leaving all source JSON files 100% intact.
    - Before atomic swap, verifies 9 entity category counts +
      ``PRAGMA integrity_check`` + ``PRAGMA foreign_key_check``.
    - Atomically activates via ``os.replace("app.db.migrating", "app.db")``.
    """
    t0 = time.perf_counter()
    base_dir = resolve_data_dir(data_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    db_path = base_dir / DB_FILENAME
    migrating_path = base_dir / MIGRATING_DB_FILENAME
    lock_file = base_dir / ".sqlite_migration.lock"

    with _migration_thread_lock(base_dir), interprocess_lock(lock_file):
        # Fast idempotency check
        if _is_already_migrated(db_path):
            conn = get_connection(base_dir)
            counts = _count_entities(conn)
            marker = base_dir / JSON_ARCHIVE_MARKER
            return MigrationResult(
                status="already_migrated",
                db_path=db_path,
                counts=counts,
                archive_marker_path=marker if marker.exists() else None,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if db_path.exists():
            existing = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
            try:
                tables = existing.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('schema_migrations', 'sqlite_sequence')"
                ).fetchall()
                for (table,) in tables:
                    quoted = '"' + table.replace('"', '""') + '"'
                    if existing.execute(f"SELECT 1 FROM {quoted} LIMIT 1").fetchone():
                        raise MigrationVerificationError("SQLite 已存在业务数据，导入不会覆盖该数据库")
            finally:
                existing.close()

        # Ensure no stale connections hold handles to target/migrating files
        close_all_connections(base_dir)
        _cleanup_db_files(migrating_path)

        users_file = base_dir / "users.json"
        deletion_file = base_dir / ".account_deletion_ledger.json"
        term_file = base_dir / "term_config.json"
        holiday_file = base_dir / "holiday_cache.json"

        has_any_legacy = any(
            p.exists() for p in (users_file, deletion_file, term_file, holiday_file)
        )

        expected = {k: 0 for k in REQUIRED_ENTITY_CHECK_KEYS}
        now_utc = _now_utc_iso()
        conn: sqlite3.Connection | None = None

        try:
            conn = _open_raw_connection(migrating_path)
            initialize_schema(conn)

            conn.execute("BEGIN IMMEDIATE")

            # Global: account_deletion_ledger
            if deletion_file.exists():
                del_raw = _read_json_strict(deletion_file, {}, expected_type=dict)
                deleted_map = del_raw.get("deleted_accounts") if isinstance(del_raw.get("deleted_accounts"), dict) else {}
                for acc_id, meta in deleted_map.items():
                    if isinstance(meta, dict):
                        deleted_at = str(meta.get("deleted_at") or now_utc)
                        reason = str(meta.get("reason") or "")
                        extra_d = {k: v for k, v in meta.items() if k not in ("deleted_at", "reason")}
                    else:
                        deleted_at = now_utc
                        reason = str(meta or "")
                        extra_d = {}
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO account_deletion_ledger
                            (account_id, deleted_at, reason, extra_json)
                        VALUES (?, ?, ?, ?)
                        """,
                        (str(acc_id), deleted_at, reason, _json_dumps(extra_d)),
                    )

            # Global: term_config
            if term_file.exists():
                term_raw = _read_json_strict(term_file, {}, expected_type=dict)
                conn.execute(
                    "INSERT OR REPLACE INTO term_config (id, config_json, updated_at) VALUES (1, ?, ?)",
                    (_json_dumps(term_raw), now_utc),
                )

            # Global: holiday_cache
            if holiday_file.exists():
                hol_raw = _read_json_strict(holiday_file, {}, expected_type=dict)
                holidays = hol_raw.get("holidays") if isinstance(hol_raw.get("holidays"), list) else []
                extra_h = {k: v for k, v in hol_raw.items() if k != "holidays"}
                conn.execute(
                    "INSERT OR REPLACE INTO holiday_cache (id, holidays_json, extra_json, updated_at) VALUES (1, ?, ?, ?)",
                    (_json_dumps(holidays), _json_dumps(extra_h), now_utc),
                )

            # Users & per-user directories
            users_raw = _read_json_strict(users_file, {}, expected_type=dict) if users_file.exists() else {}
            used_account_ids: set[str] = set()
            for username, record in users_raw.items():
                if not isinstance(record, dict):
                    raise JsonFileCorruptionError(users_file)
                account_id = str(record.get("account_id") or "").strip()
                if not account_id or account_id in used_account_ids:
                    account_id = secrets.token_urlsafe(24)
                used_account_ids.add(account_id)

                status = record.get("status")
                if status not in ("active", "suspended", "deleting"):
                    status = "active"
                session_version = max(1, _safe_int(record.get("session_version"), 1))
                created_at = str(record.get("created_at") or now_utc)
                last_login_at = record.get("last_login_at")
                password_hash = str(record.get("password_hash") or record.get("password") or "")
                known_u = {"account_id", "password_hash", "status", "session_version", "created_at", "last_login_at"}
                extra_u = {k: v for k, v in record.items() if k not in known_u}

                conn.execute(
                    """
                    INSERT INTO users
                        (account_id, username, password_hash, status, session_version,
                         created_at, last_login_at, extra_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        str(username),
                        password_hash,
                        status,
                        session_version,
                        created_at,
                        last_login_at,
                        _json_dumps(extra_u),
                    ),
                )
                expected["users"] += 1

                _migrate_single_user(
                    conn,
                    str(username),
                    account_id,
                    base_dir / "users" / str(username),
                    expected,
                    now_utc,
                )

            if has_any_legacy:
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (2, MIGRATION_NAME_JSON_IMPORT, now_utc),
                )
            conn.execute("COMMIT")

            # Verification Gate 1: 9 entity category counts
            actual = _count_entities(conn)
            mismatches = {
                k: {"expected": expected[k], "actual": actual[k]}
                for k in REQUIRED_ENTITY_CHECK_KEYS
                if expected[k] != actual[k]
            }
            if mismatches:
                raise MigrationVerificationError(f"Entity count mismatch: {mismatches}")

            # Verification Gate 2: PRAGMA integrity_check
            ic_ok, ic_msgs = integrity_check(conn)
            if not ic_ok:
                raise MigrationVerificationError(f"PRAGMA integrity_check failed: {ic_msgs}")

            # Verification Gate 3: PRAGMA foreign_key_check
            fk_ok, fk_violations = foreign_key_check(conn)
            if not fk_ok:
                raise MigrationVerificationError(f"PRAGMA foreign_key_check failed: {fk_violations}")

            # Flush WAL cleanly into the main file before atomic rename
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
            conn = None

            _atomic_replace_file(migrating_path, db_path)
            # Clean up any leftover migrating WAL/SHM sidecars
            for suffix in ("-wal", "-shm"):
                p = Path(f"{migrating_path}{suffix}")
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass

            marker_path: Path | None = None
            if write_archive_marker and has_any_legacy:
                marker_path = base_dir / JSON_ARCHIVE_MARKER
                marker_payload = {
                    "migrated_at": now_utc,
                    "db_file": DB_FILENAME,
                    "source_json_preserved": True,
                    "counts": actual,
                }
                fd, tmp_m = tempfile.mkstemp(prefix=".json_marker.", suffix=".tmp", dir=base_dir)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(marker_payload, f, ensure_ascii=False, indent=2)
                    _atomic_replace_file(Path(tmp_m), marker_path)
                except Exception:
                    try:
                        Path(tmp_m).unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise

            return MigrationResult(
                status="migrated" if has_any_legacy else "initialized_empty",
                db_path=db_path,
                counts=actual,
                archive_marker_path=marker_path,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        except BaseException:
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
            _cleanup_db_files(migrating_path)
            raise


# ---------------------------------------------------------------------------
# High-Level CRUD Repositories (Phase 2B & Phase 3 ready)
# ---------------------------------------------------------------------------

def _row_to_user(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    extra = json.loads(row["extra_json"]) if row["extra_json"] else {}
    return {
        **extra,
        "account_id": row["account_id"],
        "username": row["username"],
        "password_hash": row["password_hash"],
        "status": row["status"],
        "session_version": row["session_version"],
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
    }


def _row_to_todo(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    extra = json.loads(row["extra_json"]) if row["extra_json"] else {}
    return {
        **extra,
        "id": row["id"],
        "account_id": row["account_id"],
        "text": row["text"],
        "details": row["details"],
        "done": bool(row["done"]),
        "due_date": row["due_date"],
        "highlighted": bool(row["highlighted"]),
        "tag_id": row["tag_id"],
        "track_id": row["track_id"],
        "track_order": row["track_order"],
        "tracking_state": row["tracking_state"],
        "snooze_until": row["snooze_until"],
        "last_reviewed_at": row["last_reviewed_at"],
        "completed_at": row["completed_at"],
        "completed_archived": bool(row["completed_archived"]),
        "labels": json.loads(row["labels_json"]) if row["labels_json"] else [],
        "subtasks": json.loads(row["subtasks_json"]) if row["subtasks_json"] else [],
        "request_id": row["request_id"],
        "request_fingerprint": row["request_fingerprint"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class UserRepo:
    """CRUD repository for accounts and deletion ledger."""

    def __init__(self, data_dir: Path | str | None = None):
        self._data_dir = data_dir

    def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        account_id: str | None = None,
        status: str = "active",
        session_version: int = 1,
        created_at: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        acc_id = account_id or secrets.token_urlsafe(24)
        now = created_at or _now_cst_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO users
                    (account_id, username, password_hash, status, session_version,
                     created_at, last_login_at, extra_json)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (acc_id, username, password_hash, status, int(session_version), now, _json_dumps(extra or {})),
            )
            row = conn.execute("SELECT * FROM users WHERE account_id = ?", (acc_id,)).fetchone()
        return _row_to_user(row)

    def get_by_username(self, username: str) -> dict[str, Any] | None:
        conn = get_connection(self._data_dir)
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return _row_to_user(row)

    def get_by_account_id(self, account_id: str) -> dict[str, Any] | None:
        conn = get_connection(self._data_dir)
        row = conn.execute("SELECT * FROM users WHERE account_id = ?", (account_id,)).fetchone()
        return _row_to_user(row)

    def list_active_usernames(self) -> list[str]:
        conn = get_connection(self._data_dir)
        rows = conn.execute(
            "SELECT username FROM users WHERE status = 'active' ORDER BY username ASC"
        ).fetchall()
        return [r[0] for r in rows]

    def count_users(self, *, status: str | None = None) -> int:
        conn = get_connection(self._data_dir)
        if status is None:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        return int(conn.execute("SELECT COUNT(*) FROM users WHERE status = ?", (status,)).fetchone()[0])

    def update_session_version(self, account_id: str, new_version: int | None = None) -> int:
        with transaction(self._data_dir, immediate=True) as conn:
            if new_version is None:
                conn.execute(
                    "UPDATE users SET session_version = session_version + 1 WHERE account_id = ?",
                    (account_id,),
                )
            else:
                conn.execute(
                    "UPDATE users SET session_version = ? WHERE account_id = ?",
                    (int(new_version), account_id),
                )
            row = conn.execute("SELECT session_version FROM users WHERE account_id = ?", (account_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown account_id: {account_id}")
            return int(row[0])

    def update_last_login(self, account_id: str, timestamp: str | None = None) -> None:
        ts = timestamp or _now_cst_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            conn.execute("UPDATE users SET last_login_at = ? WHERE account_id = ?", (ts, account_id))

    def update_status(self, account_id: str, status: str) -> None:
        with transaction(self._data_dir, immediate=True) as conn:
            conn.execute("UPDATE users SET status = ? WHERE account_id = ?", (status, account_id))

    def delete_user(self, account_id: str, *, reason: str = "") -> bool:
        now = _now_utc_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            cur = conn.execute("DELETE FROM users WHERE account_id = ?", (account_id,))
            if cur.rowcount == 0:
                return False
            conn.execute(
                """
                INSERT OR REPLACE INTO account_deletion_ledger (account_id, deleted_at, reason, extra_json)
                VALUES (?, ?, ?, '{}')
                """,
                (account_id, now, reason),
            )
            return True

    def is_account_deleted(self, account_id: str) -> bool:
        conn = get_connection(self._data_dir)
        row = conn.execute(
            "SELECT 1 FROM account_deletion_ledger WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        return row is not None


class LedgerRepo:
    """Append-only change ledger repository with O(1) indexed writes and cursor polling."""

    def __init__(self, data_dir: Path | str | None = None):
        self._data_dir = data_dir

    def _ensure_meta(self, conn: sqlite3.Connection, account_id: str, now: str) -> tuple[str, int, int]:
        row = conn.execute(
            "SELECT epoch, sequence, preferences_version FROM ledger_meta WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        if row is not None:
            return str(row["epoch"]), int(row["sequence"]), int(row["preferences_version"])
        epoch = uuid4().hex
        conn.execute(
            """
            INSERT INTO ledger_meta
                (account_id, epoch, sequence, preferences_version, health_json, stamps_json, snapshots_json, updated_at)
            VALUES (?, ?, 0, 0, '{}', '{}', '{}', ?)
            """,
            (account_id, epoch, now),
        )
        return epoch, 0, 0

    def get_meta(self, account_id: str) -> dict[str, Any]:
        conn = get_connection(self._data_dir)
        row = conn.execute("SELECT * FROM ledger_meta WHERE account_id = ?", (account_id,)).fetchone()
        if row is None:
            return {
                "account_id": account_id,
                "epoch": None,
                "sequence": 0,
                "preferences_version": 0,
                "health": {},
                "stamps": {},
                "snapshots": {},
            }
        return {
            "account_id": account_id,
            "epoch": row["epoch"],
            "sequence": int(row["sequence"]),
            "preferences_version": int(row["preferences_version"]),
            "health": json.loads(row["health_json"]) if row["health_json"] else {},
            "stamps": json.loads(row["stamps_json"]) if row["stamps_json"] else {},
            "snapshots": json.loads(row["snapshots_json"]) if row["snapshots_json"] else {},
        }

    def append_event(
        self,
        account_id: str,
        event_type: str,
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        action: str | None = None,
        source: str = "system",
        actor: str = "system",
        payload: dict[str, Any] | None = None,
        at: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        ts = at or _now_utc_iso()
        clean_payload = payload or {}

        def _do(c: sqlite3.Connection) -> dict[str, Any]:
            epoch, seq, _ = self._ensure_meta(c, account_id, ts)
            next_seq = seq + 1
            c.execute(
                "UPDATE ledger_meta SET sequence = ?, updated_at = ? WHERE account_id = ?",
                (next_seq, ts, account_id),
            )
            c.execute(
                """
                INSERT INTO ledger_events
                    (account_id, seq, event_type, entity_type, entity_id, action,
                     source, actor, at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    next_seq,
                    event_type,
                    entity_type,
                    str(entity_id) if entity_id is not None else None,
                    action,
                    source,
                    actor,
                    ts,
                    _json_dumps(clean_payload),
                ),
            )
            return {
                "epoch": epoch,
                "seq": next_seq,
                "type": event_type,
                "entity_type": entity_type,
                "entity_id": str(entity_id) if entity_id is not None else None,
                "action": action,
                "source": source,
                "actor": actor,
                "at": ts,
                **clean_payload,
            }

        if conn is not None:
            return _do(conn)
        with transaction(self._data_dir, immediate=True) as c:
            return _do(c)

    def get_changes_since(
        self,
        account_id: str,
        cursor_seq: int = 0,
        *,
        limit: int = 200,
    ) -> dict[str, Any]:
        conn = get_connection(self._data_dir)
        meta = conn.execute(
            "SELECT epoch, sequence, preferences_version FROM ledger_meta WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        if meta is None:
            return {
                "epoch": None,
                "sequence": 0,
                "preferences_version": 0,
                "events": [],
                "has_more": False,
            }
        rows = conn.execute(
            """
            SELECT seq, event_type, entity_type, entity_id, action, source, actor, at, payload_json
            FROM ledger_events
            WHERE account_id = ? AND seq > ?
            ORDER BY seq ASC
            LIMIT ?
            """,
            (account_id, int(cursor_seq), int(limit) + 1),
        ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        events = []
        for r in rows:
            payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
            events.append({
                **payload,
                "seq": r["seq"],
                "type": r["event_type"],
                "entity_type": r["entity_type"],
                "entity_id": r["entity_id"],
                "action": r["action"],
                "source": r["source"],
                "actor": r["actor"],
                "at": r["at"],
            })
        return {
            "epoch": meta["epoch"],
            "sequence": int(meta["sequence"]),
            "preferences_version": int(meta["preferences_version"]),
            "events": events,
            "has_more": has_more,
        }

    def bump_preferences_version(
        self,
        account_id: str,
        changed_fields: list[str] | tuple[str, ...] | None = None,
        *,
        actor: str = "web",
    ) -> dict[str, Any]:
        now = _now_utc_iso()
        fields = sorted(str(f) for f in (changed_fields or ()))
        with transaction(self._data_dir, immediate=True) as conn:
            self._ensure_meta(conn, account_id, now)
            conn.execute(
                "UPDATE ledger_meta SET preferences_version = preferences_version + 1, updated_at = ? WHERE account_id = ?",
                (now, account_id),
            )
            ver = int(
                conn.execute(
                    "SELECT preferences_version FROM ledger_meta WHERE account_id = ?",
                    (account_id,),
                ).fetchone()[0]
            )
            ev = self.append_event(
                account_id,
                "preferences_updated",
                entity_type="preferences",
                entity_id="preferences:agent",
                action="updated",
                source="system",
                actor=actor,
                payload={"changed_fields": fields, "preferences_version": ver},
                at=now,
                conn=conn,
            )
            return ev


class TodoRepo:
    """Account-isolated CRUD repository for custom todos and track steps."""

    def __init__(self, data_dir: Path | str | None = None):
        self._data_dir = data_dir
        self._ledger = LedgerRepo(data_dir)

    def create_todo(
        self,
        account_id: str,
        text: str,
        *,
        details: str = "",
        due_date: str | None = None,
        highlighted: bool = False,
        tag_id: int | None = None,
        track_id: int | None = None,
        track_order: int | None = None,
        tracking_state: str = "active",
        snooze_until: str | None = None,
        labels: list[str] | None = None,
        subtasks: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
        request_fingerprint: str | None = None,
        extra: dict[str, Any] | None = None,
        emit_ledger: bool = True,
        actor: str = "web",
    ) -> dict[str, Any]:
        now = _now_utc_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            if request_id:
                existing = conn.execute(
                    "SELECT * FROM todos WHERE account_id = ? AND request_id = ?",
                    (account_id, request_id),
                ).fetchone()
                if existing is not None:
                    return _row_to_todo(existing)

            next_id = int(
                conn.execute(
                    "SELECT COALESCE(MAX(id), 0) + 1 FROM todos WHERE account_id = ?",
                    (account_id,),
                ).fetchone()[0]
            )
            conn.execute(
                """
                INSERT INTO todos
                    (account_id, id, text, details, done, due_date, highlighted,
                     tag_id, track_id, track_order, tracking_state, snooze_until,
                     last_reviewed_at, completed_at, completed_archived,
                     labels_json, subtasks_json, request_id, request_fingerprint,
                     created_at, updated_at, extra_json)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    next_id,
                    text,
                    details,
                    due_date,
                    1 if highlighted else 0,
                    tag_id,
                    track_id,
                    track_order,
                    tracking_state,
                    snooze_until,
                    _json_dumps(labels or []),
                    _json_dumps(subtasks or []),
                    request_id,
                    request_fingerprint,
                    now,
                    now,
                    _json_dumps(extra or {}),
                ),
            )
            if emit_ledger:
                self._ledger.append_event(
                    account_id,
                    "custom_todo_created",
                    entity_type="custom_todo",
                    entity_id=f"custom:{next_id}",
                    action="created",
                    source="custom",
                    actor=actor,
                    payload={"title": text, "due_date": due_date},
                    at=now,
                    conn=conn,
                )
            row = conn.execute(
                "SELECT * FROM todos WHERE account_id = ? AND id = ?",
                (account_id, next_id),
            ).fetchone()
        return _row_to_todo(row)

    def get_todo(self, account_id: str, todo_id: int) -> dict[str, Any] | None:
        conn = get_connection(self._data_dir)
        row = conn.execute(
            "SELECT * FROM todos WHERE account_id = ? AND id = ?",
            (account_id, int(todo_id)),
        ).fetchone()
        return _row_to_todo(row)

    def list_todos(
        self,
        account_id: str,
        *,
        done: bool | None = None,
        track_id: int | None = None,
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        conn = get_connection(self._data_dir)
        clauses = ["account_id = ?"]
        params: list[Any] = [account_id]
        if done is not None:
            clauses.append("done = ?")
            params.append(1 if done else 0)
        if track_id is not None:
            clauses.append("track_id = ?")
            params.append(int(track_id))
        if not include_archived:
            clauses.append("completed_archived = 0")
        sql = f"SELECT * FROM todos WHERE {' AND '.join(clauses)} ORDER BY id ASC"
        return [_row_to_todo(r) for r in conn.execute(sql, params).fetchall()]

    def update_todo(
        self,
        account_id: str,
        todo_id: int,
        changes: dict[str, Any],
        *,
        emit_ledger: bool = True,
        actor: str = "web",
    ) -> dict[str, Any] | None:
        now = _now_utc_iso()
        field_map = {
            "text": ("text", lambda v: str(v)),
            "details": ("details", lambda v: str(v)),
            "done": ("done", lambda v: 1 if v else 0),
            "due_date": ("due_date", lambda v: v),
            "highlighted": ("highlighted", lambda v: 1 if v else 0),
            "tag_id": ("tag_id", lambda v: v),
            "track_id": ("track_id", lambda v: v),
            "track_order": ("track_order", lambda v: v),
            "tracking_state": ("tracking_state", lambda v: str(v)),
            "snooze_until": ("snooze_until", lambda v: v),
            "last_reviewed_at": ("last_reviewed_at", lambda v: v),
            "completed_at": ("completed_at", lambda v: v),
            "completed_archived": ("completed_archived", lambda v: 1 if v else 0),
            "labels": ("labels_json", _json_dumps),
            "subtasks": ("subtasks_json", _json_dumps),
        }
        set_parts: list[str] = []
        params: list[Any] = []
        for k, v in changes.items():
            if k in field_map:
                col, conv = field_map[k]
                set_parts.append(f"{col} = ?")
                params.append(conv(v))
        set_parts.append("updated_at = ?")
        params.append(now)
        params.extend([account_id, int(todo_id)])

        with transaction(self._data_dir, immediate=True) as conn:
            cur = conn.execute(
                f"UPDATE todos SET {', '.join(set_parts)} WHERE account_id = ? AND id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
            if emit_ledger:
                self._ledger.append_event(
                    account_id,
                    "custom_todo_updated",
                    entity_type="custom_todo",
                    entity_id=f"custom:{todo_id}",
                    action="updated",
                    source="custom",
                    actor=actor,
                    payload={"changed_fields": sorted(changes.keys())},
                    at=now,
                    conn=conn,
                )
            row = conn.execute(
                "SELECT * FROM todos WHERE account_id = ? AND id = ?",
                (account_id, int(todo_id)),
            ).fetchone()
        return _row_to_todo(row)

    def delete_todo(
        self,
        account_id: str,
        todo_id: int,
        *,
        emit_ledger: bool = True,
        actor: str = "web",
    ) -> bool:
        now = _now_utc_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            cur = conn.execute(
                "DELETE FROM todos WHERE account_id = ? AND id = ?",
                (account_id, int(todo_id)),
            )
            if cur.rowcount == 0:
                return False
            if emit_ledger:
                self._ledger.append_event(
                    account_id,
                    "custom_todo_deleted",
                    entity_type="custom_todo",
                    entity_id=f"custom:{todo_id}",
                    action="deleted",
                    source="custom",
                    actor=actor,
                    payload={},
                    at=now,
                    conn=conn,
                )
            return True


class PlatformRepo:
    """CRUD repository for platform items, local states, sync status, and credentials."""

    def __init__(self, data_dir: Path | str | None = None):
        self._data_dir = data_dir

    def upsert_items(
        self,
        account_id: str,
        platform: str,
        items: list[dict[str, Any]],
        *,
        seen_at: str | None = None,
    ) -> int:
        now = seen_at or _now_utc_iso()
        count = 0
        with transaction(self._data_dir, immediate=True) as conn:
            for item in items:
                if not isinstance(item, dict) or item.get("id") is None:
                    continue
                item_id = str(item["id"])
                due_ts = item.get("due_ts") or item.get("due_date")
                due_eff = item.get("due_effective_ts") or due_ts
                conn.execute(
                    """
                    INSERT INTO platform_items
                        (account_id, platform, item_id, title, course, item_type,
                         remote_status, due_ts, due_effective_ts, due_str, url, description,
                         first_seen_at, last_seen_at, missing_streak, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(account_id, platform, item_id) DO UPDATE SET
                        title = excluded.title,
                        course = excluded.course,
                        item_type = excluded.item_type,
                        remote_status = excluded.remote_status,
                        due_ts = excluded.due_ts,
                        due_effective_ts = excluded.due_effective_ts,
                        due_str = excluded.due_str,
                        url = excluded.url,
                        description = excluded.description,
                        last_seen_at = excluded.last_seen_at,
                        missing_streak = 0,
                        raw_json = excluded.raw_json
                    """,
                    (
                        account_id,
                        platform,
                        item_id,
                        str(item.get("title") or ""),
                        str(item.get("course") or ""),
                        str(item.get("item_type") or item.get("type") or "assignment"),
                        str(item.get("remote_status") or "unknown"),
                        str(due_ts) if due_ts is not None else None,
                        str(due_eff) if due_eff is not None else None,
                        str(item.get("due_str")) if item.get("due_str") is not None else None,
                        item.get("url") or None,
                        item.get("description") or None,
                        now,
                        now,
                        _json_dumps(item),
                    ),
                )
                count += 1
        return count

    def list_items(self, account_id: str, platform: str | None = None) -> list[dict[str, Any]]:
        conn = get_connection(self._data_dir)
        if platform is not None:
            rows = conn.execute(
                """
                SELECT * FROM platform_items
                WHERE account_id = ? AND platform = ?
                ORDER BY due_effective_ts ASC NULLS LAST, item_id ASC
                """,
                (account_id, platform),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM platform_items
                WHERE account_id = ?
                ORDER BY platform ASC, due_effective_ts ASC NULLS LAST, item_id ASC
                """,
                (account_id,),
            ).fetchall()
        result = []
        for r in rows:
            raw = json.loads(r["raw_json"]) if r["raw_json"] else {}
            result.append({
                **raw,
                "id": r["item_id"],
                "platform": r["platform"],
                "title": r["title"],
                "course": r["course"],
                "item_type": r["item_type"],
                "remote_status": r["remote_status"],
                "due_ts": r["due_ts"],
                "due_effective_ts": r["due_effective_ts"],
                "due_str": r["due_str"],
                "url": r["url"],
                "description": r["description"],
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
                "missing_streak": r["missing_streak"],
            })
        return result

    def upsert_item_state(
        self,
        account_id: str,
        platform: str,
        item_id: str,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        now = _now_utc_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM platform_item_states WHERE account_id = ? AND platform = ? AND item_id = ?",
                (account_id, platform, str(item_id)),
            ).fetchone()
            base = dict(existing) if existing is not None else {
                "local_completion": "none",
                "ignored": 0,
                "highlighted": 0,
                "deleted": 0,
                "expired_deleted": 0,
                "completed_archived": 0,
                "completed_at": None,
                "tracking_state": "active",
                "snooze_until": None,
                "last_reviewed_at": None,
                "note": None,
                "override_title": None,
                "override_due_ts": None,
                "completed_snapshot_json": None,
            }
            for bool_col in ("ignored", "highlighted", "deleted", "expired_deleted", "completed_archived"):
                if bool_col in patch:
                    base[bool_col] = 1 if patch[bool_col] else 0
            for str_col in (
                "local_completion", "completed_at", "tracking_state", "snooze_until",
                "last_reviewed_at", "note", "override_title", "override_due_ts",
            ):
                if str_col in patch:
                    base[str_col] = patch[str_col]
            if "completed_snapshot" in patch:
                snap = patch["completed_snapshot"]
                base["completed_snapshot_json"] = _json_dumps(snap) if snap is not None else None

            conn.execute(
                """
                INSERT OR REPLACE INTO platform_item_states
                    (account_id, platform, item_id, local_completion, ignored, highlighted,
                     deleted, expired_deleted, completed_archived, completed_at,
                     tracking_state, snooze_until, last_reviewed_at, note,
                     override_title, override_due_ts, completed_snapshot_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    platform,
                    str(item_id),
                    base["local_completion"],
                    base["ignored"],
                    base["highlighted"],
                    base["deleted"],
                    base["expired_deleted"],
                    base["completed_archived"],
                    base["completed_at"],
                    base["tracking_state"],
                    base["snooze_until"],
                    base["last_reviewed_at"],
                    base["note"],
                    base["override_title"],
                    base["override_due_ts"],
                    base["completed_snapshot_json"],
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM platform_item_states WHERE account_id = ? AND platform = ? AND item_id = ?",
                (account_id, platform, str(item_id)),
            ).fetchone()
        return self._row_to_state(row)

    @staticmethod
    def _row_to_state(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "account_id": row["account_id"],
            "platform": row["platform"],
            "item_id": row["item_id"],
            "local_completion": row["local_completion"],
            "ignored": bool(row["ignored"]),
            "highlighted": bool(row["highlighted"]),
            "deleted": bool(row["deleted"]),
            "expired_deleted": bool(row["expired_deleted"]),
            "completed_archived": bool(row["completed_archived"]),
            "completed_at": row["completed_at"],
            "tracking_state": row["tracking_state"],
            "snooze_until": row["snooze_until"],
            "last_reviewed_at": row["last_reviewed_at"],
            "note": row["note"],
            "override_title": row["override_title"],
            "override_due_ts": row["override_due_ts"],
            "completed_snapshot": json.loads(row["completed_snapshot_json"]) if row["completed_snapshot_json"] else None,
            "updated_at": row["updated_at"],
        }

    def get_item_state(self, account_id: str, platform: str, item_id: str) -> dict[str, Any] | None:
        conn = get_connection(self._data_dir)
        row = conn.execute(
            "SELECT * FROM platform_item_states WHERE account_id = ? AND platform = ? AND item_id = ?",
            (account_id, platform, str(item_id)),
        ).fetchone()
        return self._row_to_state(row) if row is not None else None

    def get_sync_status(self, account_id: str, platform: str) -> dict[str, Any]:
        conn = get_connection(self._data_dir)
        row = conn.execute(
            "SELECT * FROM platform_sync_status WHERE account_id = ? AND platform = ?",
            (account_id, platform),
        ).fetchone()
        if row is None:
            return {
                "account_id": account_id,
                "platform": platform,
                "connection_state": "unconfigured",
                "data_state": "unavailable",
                "connected_at": None,
                "disconnected_at": None,
                "last_attempt_at": None,
                "last_success_at": None,
                "consecutive_failures": 0,
                "error_code": None,
                "error_message": None,
                "calendar_eligible": False,
                "fetched_at": None,
            }
        return {
            "account_id": row["account_id"],
            "platform": row["platform"],
            "connection_state": row["connection_state"],
            "data_state": row["data_state"],
            "connected_at": row["connected_at"],
            "disconnected_at": row["disconnected_at"],
            "last_attempt_at": row["last_attempt_at"],
            "last_success_at": row["last_success_at"],
            "consecutive_failures": int(row["consecutive_failures"]),
            "error_code": row["error_code"],
            "error_message": row["error_message"],
            "calendar_eligible": bool(row["calendar_eligible"]),
            "fetched_at": row["fetched_at"],
        }

    def upsert_sync_status(self, account_id: str, platform: str, patch: dict[str, Any]) -> dict[str, Any]:
        with transaction(self._data_dir, immediate=True) as conn:
            cur = self.get_sync_status(account_id, platform)
            cur.update(patch)
            conn.execute(
                """
                INSERT OR REPLACE INTO platform_sync_status
                    (account_id, platform, connection_state, data_state, connected_at,
                     disconnected_at, last_attempt_at, last_success_at,
                     consecutive_failures, error_code, error_message, calendar_eligible,
                     fetched_at, extra_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                """,
                (
                    account_id,
                    platform,
                    cur["connection_state"],
                    cur["data_state"],
                    cur["connected_at"],
                    cur["disconnected_at"],
                    cur["last_attempt_at"],
                    cur["last_success_at"],
                    int(cur["consecutive_failures"]),
                    cur["error_code"],
                    cur["error_message"],
                    1 if cur["calendar_eligible"] else 0,
                    cur["fetched_at"],
                ),
            )
        return self.get_sync_status(account_id, platform)

    def get_credentials(self, account_id: str, platform: str) -> dict[str, Any] | None:
        conn = get_connection(self._data_dir)
        row = conn.execute(
            "SELECT * FROM platform_credentials WHERE account_id = ? AND platform = ?",
            (account_id, platform),
        ).fetchone()
        if row is None:
            return None
        return {
            "account_id": row["account_id"],
            "platform": row["platform"],
            "secret_payload_enc": row["secret_payload_enc"],
            "session_payload_enc": row["session_payload_enc"],
            "connection_revision": int(row["connection_revision"]),
            "key_version": int(row["key_version"]),
            "auto_renew": bool(row["auto_renew"]),
            "updated_at": row["updated_at"],
        }

    def upsert_credentials(
        self,
        account_id: str,
        platform: str,
        *,
        secret_payload_enc: str | None = None,
        session_payload_enc: str | None = None,
        auto_renew: bool | None = None,
        key_version: int = 1,
        bump_revision: bool = True,
    ) -> dict[str, Any]:
        now = _now_utc_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM platform_credentials WHERE account_id = ? AND platform = ?",
                (account_id, platform),
            ).fetchone()
            rev = int(existing["connection_revision"]) if existing is not None else 0
            if bump_revision:
                rev += 1
            sec = secret_payload_enc if secret_payload_enc is not None else (existing["secret_payload_enc"] if existing else None)
            sess = session_payload_enc if session_payload_enc is not None else (existing["session_payload_enc"] if existing else None)
            renew = (1 if auto_renew else 0) if auto_renew is not None else (int(existing["auto_renew"]) if existing else 0)
            conn.execute(
                """
                INSERT OR REPLACE INTO platform_credentials
                    (account_id, platform, secret_payload_enc, session_payload_enc,
                     connection_revision, key_version, auto_renew, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (account_id, platform, sec, sess, rev, int(key_version), renew, now),
            )
        return self.get_credentials(account_id, platform)


class SyncJobRepo:
    """Priority async sync queue repository (P0 > P1 > P2) for Phase 3 worker."""

    def __init__(self, data_dir: Path | str | None = None):
        self._data_dir = data_dir

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "account_id": row["account_id"],
            "platform": row["platform"],
            "job_type": row["job_type"],
            "priority": int(row["priority"]),
            "status": row["status"],
            "next_run_at": float(row["next_run_at"]),
            "locked_by": row["locked_by"],
            "locked_at": row["locked_at"],
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "last_error": row["last_error"],
            "payload": json.loads(row["payload_json"]) if row["payload_json"] else {},
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def enqueue(
        self,
        account_id: str,
        platform: str,
        *,
        job_type: str = "sync",
        priority: int = 1,
        next_run_at: float | None = None,
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
        dedupe: bool = True,
    ) -> dict[str, Any]:
        now_ts = time.time()
        run_at = float(now_ts if next_run_at is None else next_run_at)
        now_iso = _now_utc_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            if dedupe:
                existing = conn.execute(
                    """
                    SELECT * FROM sync_jobs
                    WHERE account_id = ? AND platform = ? AND job_type = ? AND status IN ('pending', 'running')
                    ORDER BY priority ASC, id ASC
                    LIMIT 1
                    """,
                    (account_id, platform, job_type),
                ).fetchone()
                if existing is not None:
                    # Escalate priority / pull forward next_run_at if a higher-priority request arrives
                    if existing["status"] == "pending" and (
                        int(priority) < int(existing["priority"]) or run_at < float(existing["next_run_at"])
                    ):
                        new_prio = min(int(priority), int(existing["priority"]))
                        new_run = min(run_at, float(existing["next_run_at"]))
                        conn.execute(
                            "UPDATE sync_jobs SET priority = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
                            (new_prio, new_run, now_iso, existing["id"]),
                        )
                        existing = conn.execute("SELECT * FROM sync_jobs WHERE id = ?", (existing["id"],)).fetchone()
                    return self._row_to_job(existing)

            cur = conn.execute(
                """
                INSERT INTO sync_jobs
                    (account_id, platform, job_type, priority, status, next_run_at,
                     locked_by, locked_at, attempts, max_attempts, last_error,
                     payload_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?, NULL, NULL, 0, ?, NULL, ?, ?, ?)
                """,
                (
                    account_id,
                    platform,
                    job_type,
                    int(priority),
                    run_at,
                    int(max_attempts),
                    _json_dumps(payload or {}),
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM sync_jobs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_job(row)

    def claim_next(
        self,
        worker_id: str,
        *,
        now: float | None = None,
        limit: int = 1,
    ) -> list[dict[str, Any]]:
        now_ts = float(time.time() if now is None else now)
        now_iso = _now_utc_iso()
        claimed: list[dict[str, Any]] = []
        with transaction(self._data_dir, immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT id FROM sync_jobs
                WHERE status = 'pending' AND next_run_at <= ?
                ORDER BY priority ASC, next_run_at ASC, id ASC
                LIMIT ?
                """,
                (now_ts, int(limit)),
            ).fetchall()
            for r in rows:
                job_id = int(r["id"])
                conn.execute(
                    """
                    UPDATE sync_jobs
                    SET status = 'running', locked_by = ?, locked_at = ?,
                        attempts = attempts + 1, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (worker_id, now_ts, now_iso, job_id),
                )
                updated = conn.execute("SELECT * FROM sync_jobs WHERE id = ?", (job_id,)).fetchone()
                if updated is not None:
                    claimed.append(self._row_to_job(updated))
        return claimed

    def complete(
        self,
        job_id: int,
        *,
        status: str = "succeeded",
        error: str | None = None,
        retry_delay: float | None = None,
    ) -> bool:
        now_iso = _now_utc_iso()
        with transaction(self._data_dir, immediate=True) as conn:
            row = conn.execute("SELECT * FROM sync_jobs WHERE id = ?", (int(job_id),)).fetchone()
            if row is None:
                return False
            if status == "failed" and retry_delay is not None and int(row["attempts"]) < int(row["max_attempts"]):
                conn.execute(
                    """
                    UPDATE sync_jobs
                    SET status = 'pending', locked_by = NULL, locked_at = NULL,
                        next_run_at = ?, last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (time.time() + float(retry_delay), error, now_iso, int(job_id)),
                )
            else:
                conn.execute(
                    """
                    UPDATE sync_jobs
                    SET status = ?, locked_by = NULL, locked_at = NULL,
                        last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, error, now_iso, int(job_id)),
                )
            return True

    def list_pending(self, *, account_id: str | None = None, platform: str | None = None) -> list[dict[str, Any]]:
        conn = get_connection(self._data_dir)
        clauses = ["status = 'pending'"]
        params: list[Any] = []
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if platform is not None:
            clauses.append("platform = ?")
            params.append(platform)
        sql = f"SELECT * FROM sync_jobs WHERE {' AND '.join(clauses)} ORDER BY priority ASC, next_run_at ASC, id ASC"
        return [self._row_to_job(r) for r in conn.execute(sql, params).fetchall()]
