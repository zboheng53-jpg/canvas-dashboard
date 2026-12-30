"""Safe operations CLI for SQLite WAL verification, zero-loss migration, and hot backup.

Usage:
    python scripts/migrate_to_sqlite.py [--data-dir PATH] --check
    python scripts/migrate_to_sqlite.py [--data-dir PATH] --migrate
    python scripts/migrate_to_sqlite.py [--data-dir PATH] --backup DEST_PATH
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import db  # noqa: E402
from storage import JsonFileCorruptionError  # noqa: E402


def _inspect_legacy_json_counts(data_dir: Path) -> tuple[bool, dict[str, int]]:
    """Strictly read-only scan of legacy JSON files producing the 9-category entity counts.

    Also validates JSON syntax for every legacy file (fail-closed on corruption)
    without writing or modifying any file on disk.
    """
    users_file = data_dir / "users.json"
    deletion_file = data_dir / ".account_deletion_ledger.json"
    term_file = data_dir / "term_config.json"
    holiday_file = data_dir / "holiday_cache.json"

    has_legacy = any(p.exists() for p in (users_file, deletion_file, term_file, holiday_file))
    counts = {k: 0 for k in db.REQUIRED_ENTITY_CHECK_KEYS}

    if deletion_file.exists():
        db._read_json_strict(deletion_file, {}, expected_type=dict)
    if term_file.exists():
        db._read_json_strict(term_file, {}, expected_type=dict)
    if holiday_file.exists():
        db._read_json_strict(holiday_file, {}, expected_type=dict)

    users_raw = db._read_json_strict(users_file, {}, expected_type=dict) if users_file.exists() else {}
    for username, record in users_raw.items():
        if not isinstance(record, dict):
            raise JsonFileCorruptionError(users_file)
        counts["users"] += 1

        user_dir = data_dir / "users" / str(username)
        if not user_dir.is_dir():
            continue

        # Validate non-counted JSON files as well so --check catches any corruption early.
        db._read_json_strict(user_dir / "dashboard_preferences.json", {}, expected_type=dict)
        db._read_json_strict(user_dir / "agent_preferences.json", {}, expected_type=dict)
        db._read_json_strict(user_dir / "config.json", {}, expected_type=dict)
        db._read_json_strict(user_dir / "custom_todos_meta.json", {}, expected_type=dict)
        zhs_cookies_path = user_dir / "zhihuishu_cookies.json"
        if zhs_cookies_path.exists():
            db._read_json_strict(zhs_cookies_path, None)
        if (user_dir / "course_schedule.json").exists():
            db._read_json_strict(user_dir / "course_schedule.json", {}, expected_type=dict)
        db._read_json_strict(user_dir / "platform_sync_status.json", {"platforms": {}}, expected_type=dict)
        db._read_json_strict(user_dir / "zhihuishu_status.json", {}, expected_type=dict)
        db._read_json_strict(user_dir / "external_subtasks.json", {}, expected_type=dict)
        if (user_dir / "agent_token.json").exists():
            db._read_json_strict(user_dir / "agent_token.json", {}, expected_type=dict)
        if (user_dir / "apple_calendar.json").exists():
            db._read_json_strict(user_dir / "apple_calendar.json", {}, expected_type=dict)

        # 1. custom_tags
        tags_data = db._read_json_strict(user_dir / "custom_tags.json", {"tags": []}, expected_type=dict)
        seen_tag_keys: set[str] = set()
        for tag in tags_data.get("tags") or []:
            if not isinstance(tag, dict):
                continue
            raw_name = tag.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            name_key = db._normalize_tag_key(raw_name.strip()[:24])
            if name_key in seen_tag_keys:
                continue
            seen_tag_keys.add(name_key)
            counts["custom_tags"] += 1

        # 2. tracks / projects
        projects_raw = db._read_json_strict(
            user_dir / "projects.json",
            {"projects": []},
            expected_type=(dict, list),
        )
        project_list = projects_raw if isinstance(projects_raw, list) else (projects_raw.get("projects") or [])
        for proj in project_list:
            if isinstance(proj, dict) and not proj.get("deleted_at"):
                counts["tracks"] += 1

        # 3. todos
        todos_list = db._read_json_strict(user_dir / "custom_todos.json", [], expected_type=list)
        counts["todos"] += sum(1 for t in todos_list if isinstance(t, dict))

        # 4. recurring_series
        rec_store = db._read_json_strict(user_dir / "recurring_todos.json", {"series": []}, expected_type=dict)
        counts["recurring_series"] += sum(1 for s in (rec_store.get("series") or []) if isinstance(s, dict))

        # 5. schedule_items
        sched_data = db._read_json_strict(
            user_dir / "schedule_items.json",
            {"recurring": [], "one_off": []},
            expected_type=dict,
        )
        for kind in ("recurring", "one_off"):
            counts["schedule_items"] += sum(1 for it in (sched_data.get(kind) or []) if isinstance(it, dict))

        # 6 & 7. platform_items & platform_item_states
        for plat in db.PLATFORMS:
            cache_path = user_dir / f"{plat}_cache.json"
            if cache_path.exists():
                cache_raw = db._read_json_strict(cache_path, [], expected_type=(dict, list))
                if isinstance(cache_raw, dict):
                    rows = cache_raw.get("items") if isinstance(cache_raw.get("items"), list) else []
                else:
                    rows = cache_raw
                dedup_ids = {str(it["id"]) for it in rows if isinstance(it, dict) and it.get("id") is not None}
                counts["platform_items"] += len(dedup_ids)

            state_path = user_dir / f"{plat}_state.json"
            if state_path.exists():
                raw_state = db._read_json_strict(state_path, {}, expected_type=dict)
                all_state_ids: set[str] = set()
                for list_key in ("completed", "reopened", "hidden", "highlighted", "deleted", "expired_deleted", "completed_archived"):
                    all_state_ids.update(str(x) for x in (raw_state.get(list_key) or []))
                for map_key in ("completed_at", "notes", "overrides", "completed_items", "tracking"):
                    mapping = raw_state.get(map_key)
                    if isinstance(mapping, dict):
                        all_state_ids.update(str(k) for k in mapping)
                counts["platform_item_states"] += len(all_state_ids)

        # 8. ledger_events
        ledger_file = user_dir / "agent_changes.json"
        if ledger_file.exists():
            ledger_raw = db._read_json_strict(ledger_file, {}, expected_type=dict)
            events = ledger_raw.get("events") if isinstance(ledger_raw.get("events"), list) else []
            counts["ledger_events"] += sum(1 for ev in events if isinstance(ev, dict))

    return has_legacy, counts


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def run_check(data_dir: Path) -> dict[str, Any]:
    """Read-only check of legacy JSON and (if present) SQLite ``app.db``."""
    resolved = db.resolve_data_dir(data_dir)
    db_path = resolved / db.DB_FILENAME
    has_legacy, legacy_counts = _inspect_legacy_json_counts(resolved)

    if not db_path.exists():
        return {
            "ok": True,
            "mode": "check",
            "data_dir": str(resolved),
            "db_path": str(db_path),
            "db_exists": False,
            "migrated": False,
            "legacy_json_present": has_legacy,
            "legacy_counts": legacy_counts,
            "db_counts": None,
            "counts_match": None,
            "quick_check_ok": None,
            "integrity_ok": None,
            "foreign_keys_ok": None,
        }

    conn = _open_readonly_sqlite(db_path)
    try:
        qc_ok, qc_msgs = db.quick_check(conn=conn)
        ic_ok, ic_msgs = db.integrity_check(conn)
        fk_ok, fk_violations = db.foreign_key_check(conn)

        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        has_schema = "schema_migrations" in tables and all(
            t in tables for t in (
                "users", "todos", "tracks", "custom_tags", "recurring_series",
                "schedule_items", "platform_items", "platform_item_states", "ledger_events",
            )
        )
        db_counts = db._count_entities(conn) if has_schema else None
        migrations = (
            [r[0] for r in conn.execute("SELECT name FROM schema_migrations ORDER BY version ASC").fetchall()]
            if "schema_migrations" in tables
            else []
        )
    finally:
        conn.close()

    counts_match = (db_counts == legacy_counts) if (db_counts is not None and has_legacy) else None
    mismatches = (
        {
            k: {"legacy": legacy_counts[k], "db": db_counts[k]}
            for k in db.REQUIRED_ENTITY_CHECK_KEYS
            if legacy_counts[k] != db_counts[k]
        }
        if (db_counts is not None and has_legacy and not counts_match)
        else {}
    )
    overall_ok = bool(qc_ok and ic_ok and fk_ok and has_schema)
    return {
        "ok": overall_ok,
        "mode": "check",
        "data_dir": str(resolved),
        "db_path": str(db_path),
        "db_exists": True,
        "migrated": bool(migrations),
        "migrations": migrations,
        "legacy_json_present": has_legacy,
        "legacy_counts": legacy_counts,
        "db_counts": db_counts,
        "counts_match": counts_match,
        "count_mismatches": mismatches,
        "quick_check_ok": qc_ok,
        "quick_check_messages": qc_msgs,
        "integrity_ok": ic_ok,
        "integrity_messages": ic_msgs,
        "foreign_keys_ok": fk_ok,
        "foreign_key_violations": fk_violations,
    }


def run_migrate(data_dir: Path) -> dict[str, Any]:
    """Execute zero-loss JSON -> SQLite migration and verify all 9 entity counts."""
    resolved = db.resolve_data_dir(data_dir)
    result = db.migrate_json_to_sqlite(resolved)
    try:
        conn = db.get_connection(resolved, init_schema=False)
        verified_counts = db._count_entities(conn)
        ic_ok, ic_msgs = db.integrity_check(conn)
        fk_ok, fk_violations = db.foreign_key_check(conn)
    finally:
        db.close_all_connections(resolved)

    missing_keys = [k for k in db.REQUIRED_ENTITY_CHECK_KEYS if k not in verified_counts]
    if missing_keys or verified_counts != result.counts or not ic_ok or not fk_ok:
        raise db.MigrationVerificationError(
            f"Post-migration verification failed: missing={missing_keys} ic={ic_msgs} fk={fk_violations}"
        )

    return {
        "ok": True,
        "mode": "migrate",
        "status": result.status,
        "data_dir": str(resolved),
        "db_path": str(result.db_path),
        "counts": verified_counts,
        "verified_categories": len(db.REQUIRED_ENTITY_CHECK_KEYS),
        "integrity_ok": ic_ok,
        "foreign_keys_ok": fk_ok,
        "archive_marker_path": str(result.archive_marker_path) if result.archive_marker_path else None,
        "elapsed_ms": round(result.elapsed_ms, 2),
    }


def run_backup(data_dir: Path, dest_path: Path) -> dict[str, Any]:
    """Create a verified online hot backup of ``app.db`` via ``db.backup_database``."""
    resolved = db.resolve_data_dir(data_dir)
    src_db = resolved / db.DB_FILENAME
    if not src_db.exists():
        raise FileNotFoundError(f"SQLite database does not exist: {src_db}")

    try:
        backup_path = db.backup_database(dest_path, resolved, verify=True)
    finally:
        db.close_all_connections(resolved)

    conn = _open_readonly_sqlite(backup_path)
    try:
        qc_ok, qc_msgs = db.quick_check(conn=conn)
        counts = db._count_entities(conn)
    finally:
        conn.close()

    if not qc_ok:
        raise db.DatabaseError(f"Hot backup quick_check failed: {qc_msgs}")

    return {
        "ok": True,
        "mode": "backup",
        "data_dir": str(resolved),
        "source_db": str(src_db),
        "backup_path": str(backup_path),
        "size_bytes": backup_path.stat().st_size,
        "quick_check_ok": qc_ok,
        "counts": counts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Canvas Dashboard SQLite migration, verification, and online hot backup tool."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Target data directory (defaults to CANVAS_DASHBOARD_DATA_DIR or ./data).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="Read-only check of legacy JSON files and SQLite app.db integrity & 9-category counts.",
    )
    mode.add_argument(
        "--migrate",
        action="store_true",
        help="Run zero-loss idempotent JSON -> SQLite migration and verify 9-category counts.",
    )
    mode.add_argument(
        "--backup",
        type=Path,
        metavar="DEST",
        help="Create an online SQLite hot backup at DEST using sqlite3.Connection.backup().",
    )
    args = parser.parse_args(argv)

    try:
        data_dir = db.resolve_data_dir(args.data_dir)
        if args.check:
            payload = run_check(data_dir)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if payload["ok"] else 1
        if args.migrate:
            payload = run_migrate(data_dir)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        payload = run_backup(data_dir, args.backup)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
