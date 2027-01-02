"""Per-account change cursor over platform snapshots, local state transitions, and preferences.

Large 6-platform snapshots live in a separate `agent_snapshots.json` file so
lightweight todo/state mutations only rewrite the tiny `agent_changes.json` ledger.
"""
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import threading
from uuid import uuid4

import auth
import user_paths
from action_contract import custom_action_ref, platform_action_ref as assignment_id
from storage import (
    JsonFileCorruptionError,
    _account_write,
    _lock_for,
    delete_file,
    interprocess_lock,
    locked_json_update,
    read_json_file,
    write_json_file,
)
from task_state import normalize_remote_status

logger = logging.getLogger(__name__)
MAX_EVENTS = 512
MAX_APPLIED_TX_IDS = 1024

_PARTIAL_ERROR_CODES = frozenset({"sync_incomplete", "partial_fetch", "zhs_partial_sync"})
_pending_resync_lock = threading.Lock()
_pending_resync_tokens: dict[str, dict] = {}


class LedgerWriteError(RuntimeError):
    """Raised when persisting an Agent change ledger update fails."""

ENTITY_TYPES = frozenset({
    "custom_todo",
    "recurring_todo",
    "track",
    "tag",
    "schedule_item",
    "timetable",
    "platform_assignment",
    "preferences",
})

_ENTITY_SOURCE = {
    "custom_todo": "custom",
    "recurring_todo": "recurring",
    "track": "track",
    "tag": "tag",
    "schedule_item": "schedule",
    "timetable": "timetable",
    "platform_assignment": "platform",
    "preferences": "system",
}

_KNOWN_PLATFORMS = frozenset({
    "canvas",
    "haoke",
    "zhixuemeng",
    "zhihuishu",
    "ketangpai",
    "tongjioj",
})


def _path(username):
    return user_paths.user_dir(username) / "agent_changes.json"


def _snapshots_path(username):
    return user_paths.user_dir(username) / "agent_snapshots.json"


def _resync_marker_path(username):
    return user_paths.user_dir(username) / "agent_ledger_resync.json"


def _user_key(username):
    return os.path.normcase(os.path.abspath(user_paths.user_dir(username)))


def _validate_resync_marker(raw, path):
    if not isinstance(raw, dict) or not isinstance(raw.get("epoch"), str) or not raw["epoch"]:
        raise JsonFileCorruptionError(path)
    return raw


def mark_resync_required(username, *, reason="ledger_write_failed"):
    """Record a ledger write gap so incremental Agent sync forces a full resync."""
    marker = {
        "epoch": uuid4().hex,
        "reason": str(reason or "ledger_write_failed")[:200],
        "at": datetime.now(timezone.utc).isoformat(),
    }
    key = _user_key(username)
    with _pending_resync_lock:
        _pending_resync_tokens[key] = dict(marker)
    marker_path = _resync_marker_path(username)
    try:
        with _account_write(marker_path), _lock_for(marker_path), interprocess_lock(marker_path):
            if marker_path.exists():
                _validate_resync_marker(read_json_file(marker_path, None), marker_path)
            with _pending_resync_lock:
                latest = dict(_pending_resync_tokens.get(key) or marker)
            write_json_file(marker_path, latest)
    except JsonFileCorruptionError:
        raise
    except Exception:
        logger.warning(
            "Unable to persist ledger resync marker for %s; keeping in-memory marker",
            username,
        )
    return marker


def _read_pending_resync(username):
    key = _user_key(username)
    with _pending_resync_lock:
        mem = dict(_pending_resync_tokens[key]) if key in _pending_resync_tokens else None
    marker_path = _resync_marker_path(username)
    disk = None
    if marker_path.exists():
        raw = read_json_file(marker_path, None)
        disk = _validate_resync_marker(raw, marker_path)
    if mem and disk:
        return mem if (mem.get("at", "") >= disk.get("at", "")) else disk
    return mem or disk


def _clear_pending_resync(username, applied_epoch):
    key = _user_key(username)
    marker_path = _resync_marker_path(username)
    with _account_write(marker_path), _lock_for(marker_path), interprocess_lock(marker_path):
        disk_marker = None
        if marker_path.exists():
            disk_marker = _validate_resync_marker(read_json_file(marker_path, None), marker_path)
        with _pending_resync_lock:
            current = _pending_resync_tokens.get(key)
            if current is not None and current.get("epoch") != applied_epoch:
                return
            if disk_marker is not None and disk_marker.get("epoch") != applied_epoch:
                return
            _pending_resync_tokens.pop(key, None)
        if marker_path.exists():
            try:
                delete_file(marker_path)
            except OSError:
                logger.warning("Unable to remove ledger resync marker for %s", username)


def _apply_pending_resync(state, pending):
    if not pending:
        return None
    new_epoch = pending["epoch"]
    if state.get("epoch") != new_epoch:
        state["epoch"] = new_epoch
        state["sequence"] = int(state.get("sequence", 0)) + 1
        state["events"] = []
    return new_epoch


def _fail_ledger_write(username, context, exc):
    if isinstance(exc, JsonFileCorruptionError):
        raise exc
    if isinstance(exc, LedgerWriteError):
        raise exc
    mark_resync_required(username, reason=f"{context}:{type(exc).__name__}")
    logger.exception("Agent ledger write failed (%s) for %s", context, username)
    raise LedgerWriteError(f"Agent ledger write failed ({context}): {exc}") from exc


def _empty():
    return {
        "epoch": None,
        "sequence": 0,
        "preferences_version": 0,
        "events": [],
        "applied_tx_ids": [],
        "snapshots": {},
        "health": {},
        "stamps": {},
    }


def _is_tx_applied(state, tx_id=None, event_id=None) -> bool:
    if tx_id:
        if tx_id in state.get("applied_tx_ids", ()):
            return True
        if any(ev.get("tx_id") == tx_id for ev in state.get("events", ())):
            return True
    if event_id:
        if any(ev.get("event_id") == event_id for ev in state.get("events", ())):
            return True
    return False


def _find_applied_events(state, tx_id=None, event_id=None) -> list[dict]:
    matches = []
    for ev in state.get("events", ()):
        if (tx_id and ev.get("tx_id") == tx_id) or (event_id and ev.get("event_id") == event_id):
            matches.append(dict(ev))
    return matches


def _mark_tx_applied(state, tx_id=None) -> None:
    if not tx_id:
        return
    clean = str(tx_id)
    applied = state.setdefault("applied_tx_ids", [])
    if clean not in applied:
        applied.append(clean)
        if len(applied) > MAX_APPLIED_TX_IDS:
            state["applied_tx_ids"] = applied[-MAX_APPLIED_TX_IDS:]


def canonical_entity_id(entity_type, raw_id, *, source=None):
    """Normalize an entity identifier into the unified ledger entity_id contract.

    Formats:
    - platform:<source>:<item_id>
    - custom:<id>
    - recurring:<series>:<date> (or recurring:<series>)
    - track:<id>
    - tag:<id>
    - schedule:<kind>:<id>
    - timetable:courses
    - preferences:agent
    """
    value = "" if raw_id is None else str(raw_id).strip()
    if entity_type == "platform_assignment":
        if value.startswith("platform:"):
            return value
        plat = str(source or "").strip().lower()
        if plat in _KNOWN_PLATFORMS:
            item_part = value[len(f"{plat}:"):] if value.startswith(f"{plat}:") else value
            return f"platform:{plat}:{item_part}"
        first, sep, rest = value.partition(":")
        if sep and first in _KNOWN_PLATFORMS:
            return f"platform:{first}:{rest}"
        return f"platform:{plat or 'unknown'}:{value}"

    if entity_type == "custom_todo":
        if value.startswith("custom:"):
            parts = value.split(":")
            if len(parts) >= 2 and parts[1]:
                return f"custom:{parts[1]}"
        return f"custom:{value}"

    if entity_type == "recurring_todo":
        if value.startswith("recurring:"):
            return value
        return f"recurring:{value}"

    if entity_type == "track":
        if value.startswith("track:"):
            return value
        return f"track:{value}"

    if entity_type == "tag":
        if value.startswith("tag:"):
            return value
        return f"tag:{value}"

    if entity_type == "schedule_item":
        if value.startswith("schedule:"):
            return value
        return f"schedule:{value}"

    if entity_type == "timetable":
        return "timetable:courses"

    if entity_type == "preferences":
        return "preferences:agent"

    return value


def _snapshot(username, source, *, cache_path=None):
    cached = read_json_file(cache_path or user_paths.user_dir(username) / f"{source}_cache.json", None)
    rows = cached.get("items") if isinstance(cached, dict) else cached
    if not isinstance(rows, list):
        return None
    result = {}
    for item in rows:
        if not isinstance(item, dict) or item.get("id") is None:
            return None
        key = assignment_id(source, item["id"])
        result[key] = {
            field: item.get(field)
            for field in ("title", "course", "due_ts", "url", "description", "item_type")
        }
        result[key]["remote_status"] = normalize_remote_status(item.get("remote_status"), raw_done=item.get("done"))
    return result


def _health(status):
    import sync_credibility

    connection = status.get("connection_state")
    if connection in {"unconfigured", "disconnected", "needs_reauth"}:
        return connection
    sync_state = status.get("sync_state")
    error_code = status.get("error_code")
    anomaly_code = status.get("anomaly_code")
    if sync_state == "auth_expired" or error_code in sync_credibility.AUTH_ERROR_CODES:
        return "needs_reauth"
    if (
        sync_state == "partial_success"
        or status.get("data_state") == "partial"
        or error_code in _PARTIAL_ERROR_CODES
        or error_code in sync_credibility.PARTIAL_ERROR_CODES
        or bool(status.get("unconfirmed_scopes"))
        or bool(status.get("failed_courses"))
    ):
        return "partial"
    if (
        sync_state in {"schema_anomaly", "transient_failure"}
        or bool(anomaly_code)
        or sync_credibility._is_schema_error_code(error_code)
        or status.get("directory_confirmed") is False
        or int(status.get("consecutive_failures") or 0) >= 1
        or bool(error_code)
    ):
        return "stale"
    return "connected"


def _ensure_state(state, path=None):
    defaults = _empty()
    target = Path(path) if path is not None else Path("agent_changes.json")
    if not isinstance(state, dict):
        raise JsonFileCorruptionError(target)
    if "epoch" in state and state["epoch"] is not None and not isinstance(state["epoch"], str):
        raise JsonFileCorruptionError(target)
    for int_key in ("sequence", "preferences_version"):
        if int_key in state:
            val = state[int_key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise JsonFileCorruptionError(target)
    if "events" in state:
        events = state["events"]
        if not isinstance(events, list) or any(
            not isinstance(ev, dict)
            or isinstance(ev.get("seq"), bool)
            or not isinstance(ev.get("seq"), int)
            for ev in events
        ):
            raise JsonFileCorruptionError(target)
    if "applied_tx_ids" in state:
        tx_ids = state["applied_tx_ids"]
        if not isinstance(tx_ids, list) or any(not isinstance(item, str) for item in tx_ids):
            raise JsonFileCorruptionError(target)
    for dict_key in ("snapshots", "health", "stamps"):
        if dict_key in state and not isinstance(state[dict_key], dict):
            raise JsonFileCorruptionError(target)
    for key, val in defaults.items():
        if key not in state:
            state[key] = list(val) if isinstance(val, list) else (dict(val) if isinstance(val, dict) else val)
    return state


def _load_snapshots_store(username):
    path = _snapshots_path(username)
    raw = read_json_file(path, {})
    if not isinstance(raw, dict):
        raise JsonFileCorruptionError(path)
    return raw


def _migrate_legacy_snapshots(username, legacy_snapshots):
    """Merge any legacy snapshots embedded in agent_changes.json into agent_snapshots.json."""
    if not isinstance(legacy_snapshots, dict) or not legacy_snapshots:
        return
    snap_path = _snapshots_path(username)

    def merge(current):
        if not isinstance(current, dict):
            raise JsonFileCorruptionError(snap_path)
        merged = dict(current)
        for src, data in legacy_snapshots.items():
            if src not in merged and isinstance(data, dict):
                merged[src] = data
        return merged

    try:
        locked_json_update(snap_path, {}, merge)
    except Exception as exc:
        _fail_ledger_write(username, "migrate_legacy_snapshots", exc)


def _clear_migrated_legacy_snapshots(username, ledger_path, migrated_keys):
    """Clear migrated legacy snapshot keys from agent_changes.json AFTER snapshots are persisted."""
    if not migrated_keys:
        return

    def clear_keys(raw_state):
        state = _ensure_state(raw_state, ledger_path)
        snaps = state.get("snapshots")
        if isinstance(snaps, dict) and snaps:
            for key in migrated_keys:
                snaps.pop(key, None)
        return state

    try:
        locked_json_update(ledger_path, _empty(), clear_keys)
    except Exception as exc:
        _fail_ledger_write(username, "clear_legacy_snapshots", exc)


def _finalize_legacy_snapshot_split(username, ledger_path, legacy_to_migrate):
    """Persist legacy snapshots to agent_snapshots.json BEFORE clearing agent_changes.json."""
    if not legacy_to_migrate:
        return
    _migrate_legacy_snapshots(username, legacy_to_migrate)
    _clear_migrated_legacy_snapshots(username, ledger_path, tuple(legacy_to_migrate.keys()))


def _lookup_snapshot_item(username, source, item_id, legacy_snapshots=None):
    snaps = _load_snapshots_store(username)
    platform = snaps.get(source)
    if platform is None and isinstance(legacy_snapshots, dict):
        platform = legacy_snapshots.get(source)
    if isinstance(platform, dict):
        items = platform.get("items")
        if isinstance(items, dict):
            return items.get(item_id, {})
    return {}


def _compute_snapshot_diff(source, snapshot, platform):
    """Return (planned_events, next_platform_snapshot) without mutating disk."""
    if not isinstance(platform, dict):
        return [], {"items": dict(snapshot), "missing": {}}
    previous = dict(platform.get("items") or {})
    missing = dict(platform.get("missing") or {})
    planned = []
    for item_id, item in snapshot.items():
        previous_item = previous.get(item_id)
        previous[item_id] = item
        missing.pop(item_id, None)
        if previous_item == item:
            continue
        change = {
            "id": item_id,
            "entity_id": canonical_entity_id("platform_assignment", item_id, source=source),
            "due_at": item["due_ts"],
            "title": item["title"],
            "course": item["course"],
            "url": item["url"],
            "remote_status": normalize_remote_status(item.get("remote_status")),
        }
        if item.get("item_type") is not None:
            change["item_type"] = item["item_type"]
        if previous_item is None:
            planned.append(("assignment_added", change))
            continue

        # Legacy snapshots without a status establish a baseline on their first refresh.
        old_status = normalize_remote_status(previous_item.get("remote_status"))
        status_changed = previous_item.get("remote_status") is not None and old_status != change["remote_status"]
        deadline_changed = previous_item["due_ts"] != item["due_ts"]
        details_changed = any(previous_item[key] != item[key] for key in ("title", "course", "description", "url"))
        # Attach the transition only to the first event for this item.
        transition = {"old_remote_status": old_status} if status_changed else {}
        if deadline_changed:
            planned.append(("deadline_changed", {**change, "old_due_at": previous_item["due_ts"], **transition}))
        if details_changed or (status_changed and not deadline_changed):
            planned.append(("assignment_changed", change if deadline_changed else {**change, **transition}))
    # An empty feed is ambiguous, even when the transport reports success.
    if snapshot:
        for item_id in previous.keys() - snapshot.keys():
            missing[item_id] = missing.get(item_id, 0) + 1
            if missing[item_id] >= 2:
                item = previous.pop(item_id)
                eid = canonical_entity_id("platform_assignment", item_id, source=source)
                removed_extra = {}
                if item.get("item_type") is not None:
                    removed_extra["item_type"] = item["item_type"]
                if item.get("remote_status") is not None:
                    removed_extra["remote_status"] = item["remote_status"]
                planned.append((
                    "assignment_removed",
                    {
                        "id": item_id,
                        "entity_id": eid,
                        "title": item["title"],
                        "course": item["course"],
                        "url": item["url"],
                        **removed_extra,
                    },
                ))
                del missing[item_id]
    else:
        missing.clear()
    return planned, {"items": previous, "missing": missing}


def record(username, source, status, *, successful=False, attempt=False, actor="system", tx_id=None):
    # Snapshot before taking the ledger lock. The status stamp rejects out-of-order attempts.
    ledger_path = _path(username)
    snap_path = _snapshots_path(username)
    data_dir = ledger_path.parent.parent.parent
    try:
        snapshot = _snapshot(username, source) if successful else None
    except Exception as exc:
        _fail_ledger_write(username, f"platform_snapshot:{source}", exc)
    stamp = max((status.get(field) or "" for field in (
        "last_attempt_at", "connected_at", "disconnected_at"
    )), default="")
    health = _health(status)
    clean_actor = str(actor or "system")

    with auth.account_operation(username, data_dir=data_dir):
        try:
            current_state = _ensure_state(read_json_file(ledger_path, _empty()), ledger_path)
            pending_pre = _read_pending_resync(username)
        except Exception as exc:
            _fail_ledger_write(username, f"load_ledger:{source}", exc)

        if tx_id and _is_tx_applied(current_state, tx_id):
            return

        stale_attempt = bool(
            (stamp and stamp < current_state["stamps"].get(source, ""))
            or (attempt and stamp == current_state["stamps"].get(source) and health == current_state["health"].get(source))
        )
        if stale_attempt and not pending_pre:
            return

        try:
            existing_snaps = _load_snapshots_store(username) if snapshot is not None else {}
        except Exception as exc:
            _fail_ledger_write(username, f"load_snapshots:{source}", exc)

        legacy_to_migrate = dict(current_state.get("snapshots") or {})
        planned_diff_events = []
        pending_snapshot_update = {}
        if not stale_attempt and snapshot is not None:
            platform = existing_snaps.get(source)
            if platform is None and source in legacy_to_migrate:
                platform = legacy_to_migrate.get(source)
            planned_diff_events, next_snap = _compute_snapshot_diff(source, snapshot, platform)
            pending_snapshot_update["value"] = next_snap

        # Persist agent_snapshots.json BEFORE agent_changes.json so neither new
        # snapshots nor legacy migrated snapshots can be lost or re-diffed as duplicates.
        if legacy_to_migrate or "value" in pending_snapshot_update:
            def save_snapshots(current):
                if not isinstance(current, dict):
                    raise JsonFileCorruptionError(snap_path)
                snaps = dict(current)
                for src, data in legacy_to_migrate.items():
                    if src not in snaps and isinstance(data, dict):
                        snaps[src] = data
                if "value" in pending_snapshot_update:
                    snaps[source] = pending_snapshot_update["value"]
                return snaps

            try:
                locked_json_update(snap_path, {}, save_snapshots)
            except Exception as exc:
                _fail_ledger_write(username, f"save_snapshots:{source}", exc)

        applied_resync = {"epoch": None}

        def apply(raw_state):
            state = _ensure_state(raw_state, ledger_path)
            pending = _read_pending_resync(username)
            applied_resync["epoch"] = _apply_pending_resync(state, pending)
            if tx_id and _is_tx_applied(state, tx_id):
                return state
            if stamp and stamp < state["stamps"].get(source, ""):
                return state
            if attempt and stamp == state["stamps"].get(source) and health == state["health"].get(source):
                return state
            state["epoch"] = state["epoch"] or uuid4().hex
            state["stamps"][source] = stamp

            if legacy_to_migrate and state.get("snapshots"):
                for key in legacy_to_migrate:
                    state["snapshots"].pop(key, None)

            emitted_idx = {"n": 0}

            def emit(kind, **fields):
                if fields.get("id"):
                    fields["canonical_ref"] = assignment_id(source, fields["id"])
                state["sequence"] += 1
                ev = {
                    "seq": state["sequence"],
                    "type": kind,
                    "source": source,
                    "at": datetime.now(timezone.utc).isoformat(),
                    "actor": clean_actor,
                    **fields,
                }
                if tx_id:
                    ev["tx_id"] = str(tx_id)
                    ev["event_id"] = f"{tx_id}:{emitted_idx['n']}"
                emitted_idx["n"] += 1
                state["events"].append(ev)

            prior_health = state["health"].get(source)
            state["health"][source] = health
            if prior_health != health:
                if health in {"needs_reauth", "stale", "partial"} or (health == "disconnected" and prior_health):
                    emit("platform_offline", state=health)
                if prior_health in {"needs_reauth", "stale", "partial", "disconnected"} and successful:
                    emit("platform_recovered")
            for kind, fields in planned_diff_events:
                emit(kind, **fields)
            _mark_tx_applied(state, tx_id)
            state["events"] = state["events"][-MAX_EVENTS:]
            return state

        try:
            locked_json_update(ledger_path, _empty(), apply)
        except Exception as exc:
            _fail_ledger_write(username, f"record:{source}", exc)
        if applied_resync["epoch"]:
            _clear_pending_resync(username, applied_resync["epoch"])


def record_local_state(
    username,
    source,
    raw_id,
    *,
    action=None,
    note=None,
    item_meta=None,
    actor="web",
    tx_id=None,
    event_id=None,
):
    """Record user or Agent local status/note updates so polling PAs stay in sync."""
    action_to_event = {
        "complete": "assignment_completed",
        "uncomplete": "assignment_reopened",
        "hide": "assignment_ignored",
        "unhide": "assignment_reopened",
        "delete": "assignment_removed",
    }
    event_kind = action_to_event.get(action)
    if not event_kind and note is None:
        return
    item_id = assignment_id(source, raw_id)
    eid = canonical_entity_id("platform_assignment", item_id, source=source)
    meta = item_meta if isinstance(item_meta, dict) else {}
    clean_actor = str(actor or "web")
    ledger_path = _path(username)

    # Only read agent_snapshots.json if metadata is incomplete; never rewrite it here.
    needs_snap = not (meta.get("title") and meta.get("course") and ("due_ts" in meta or "due_at" in meta))
    try:
        snap_item = _lookup_snapshot_item(username, source, item_id) if needs_snap else {}
    except Exception as exc:
        _fail_ledger_write(username, f"lookup_snapshot:{source}", exc)
    legacy_to_migrate = {}
    applied_resync = {"epoch": None}

    def apply(raw_state):
        state = _ensure_state(raw_state, ledger_path)
        pending = _read_pending_resync(username)
        applied_resync["epoch"] = _apply_pending_resync(state, pending)
        if _is_tx_applied(state, tx_id, event_id):
            return state
        state["epoch"] = state["epoch"] or uuid4().hex
        local_snap = snap_item
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
            if not local_snap:
                local_snap = (state["snapshots"].get(source) or {}).get("items", {}).get(item_id, {})
        base = {
            "id": item_id,
            "entity_id": eid,
            "canonical_ref": item_id,
            "title": meta.get("title") or local_snap.get("title"),
            "course": meta.get("course") or local_snap.get("course"),
            "due_at": meta.get("due_ts") if "due_ts" in meta else meta.get("due_at", local_snap.get("due_ts")),
            "url": meta.get("url") or local_snap.get("url"),
        }
        item_type = meta.get("item_type") or local_snap.get("item_type")
        if item_type is not None:
            base["item_type"] = item_type
        remote_status = meta.get("remote_status") or local_snap.get("remote_status")
        if remote_status is not None:
            base["remote_status"] = remote_status

        def emit(kind, **extra):
            state["sequence"] += 1
            ev = {
                "seq": state["sequence"], "type": kind, "source": source,
                "at": datetime.now(timezone.utc).isoformat(), "actor": clean_actor, **base, **extra,
            }
            if tx_id:
                ev["tx_id"] = str(tx_id)
            if event_id:
                ev["event_id"] = str(event_id)
            elif tx_id:
                ev["event_id"] = f"{tx_id}:0"
            state["events"].append(ev)

        if event_kind:
            emit(event_kind, **({"note": note} if note is not None else {}))
        elif note is not None:
            emit("assignment_note_updated", note=note)
        _mark_tx_applied(state, tx_id)
        state["events"] = state["events"][-MAX_EVENTS:]
        return state

    try:
        locked_json_update(ledger_path, _empty(), apply)
    except Exception as exc:
        _fail_ledger_write(username, f"record_local_state:{source}:{action or 'note'}", exc)
    if applied_resync["epoch"]:
        _clear_pending_resync(username, applied_resync["epoch"])
    if legacy_to_migrate:
        _finalize_legacy_snapshot_split(username, ledger_path, legacy_to_migrate)


def _prepare_entity_event_fields(entity_type, action, entity_id, payload=None, *, actor="web"):
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"Unsupported ledger entity_type: {entity_type}")
    clean_action = str(action or "").strip()
    if not clean_action:
        raise ValueError("Ledger action is required")
    clean_actor = str(actor or "web")
    data = dict(payload) if isinstance(payload, dict) else {}
    source = str(data.pop("source", None) or _ENTITY_SOURCE[entity_type])
    canon_id = canonical_entity_id(entity_type, entity_id, source=source)
    ref = None
    if entity_type == "custom_todo":
        value = str(entity_id)
        token = value.rsplit(":", 1)[-1]
        if value.startswith(f"{canon_id}:") and len(token) == 12 and all(c in "0123456789abcdef" for c in token):
            ref = value
        elif data.get("created_at"):
            ref = custom_action_ref({"id": canon_id.removeprefix("custom:"), "created_at": data["created_at"]})
    elif entity_type == "platform_assignment" and source in _KNOWN_PLATFORMS:
        ref = canon_id.removeprefix("platform:")
    elif entity_type == "recurring_todo" and canon_id.count(":") == 2:
        ref = canon_id
    if ref:
        data["canonical_ref"] = ref
    event_type = clean_action if clean_action.startswith(f"{entity_type}_") else f"{entity_type}_{clean_action}"
    return {
        **data,
        "type": event_type,
        "entity_type": entity_type,
        "action": clean_action,
        "id": canon_id,
        "entity_id": canon_id,
        "source": source,
        "actor": clean_actor,
    }


def record_entity_event(
    username,
    entity_type,
    action,
    entity_id,
    payload=None,
    *,
    actor="web",
    tx_id=None,
    event_id=None,
):
    """Record a full-entity change event with actor attribution in the account change ledger."""
    base_event = _prepare_entity_event_fields(entity_type, action, entity_id, payload, actor=actor)
    clean_action = base_event["action"]
    emitted = {}
    legacy_to_migrate = {}
    applied_resync = {"epoch": None}
    ledger_path = _path(username)

    def apply(raw_state):
        state = _ensure_state(raw_state, ledger_path)
        pending = _read_pending_resync(username)
        applied_resync["epoch"] = _apply_pending_resync(state, pending)
        if _is_tx_applied(state, tx_id, event_id):
            existing = _find_applied_events(state, tx_id, event_id)
            emitted.clear()
            if existing:
                emitted.update(existing[-1])
            return state
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
        state["epoch"] = state["epoch"] or uuid4().hex
        state["sequence"] += 1
        event = {
            **base_event,
            "seq": state["sequence"],
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if tx_id:
            event["tx_id"] = str(tx_id)
        if event_id:
            event["event_id"] = str(event_id)
        elif tx_id:
            event["event_id"] = f"{tx_id}:0"
        state["events"].append(event)
        _mark_tx_applied(state, tx_id)
        state["events"] = state["events"][-MAX_EVENTS:]
        emitted.clear()
        emitted.update(event)
        return state

    try:
        locked_json_update(ledger_path, _empty(), apply)
    except Exception as exc:
        _fail_ledger_write(username, f"record_entity_event:{entity_type}:{clean_action}", exc)
    if applied_resync["epoch"]:
        _clear_pending_resync(username, applied_resync["epoch"])
    if legacy_to_migrate:
        _finalize_legacy_snapshot_split(username, ledger_path, legacy_to_migrate)
    return emitted


def record_preferences_updated(username, changed_fields=None, *, actor="web", tx_id=None, event_id=None):
    """Bump preferences version and emit a change event so polling PAs reload rules."""
    fields = sorted(str(f) for f in (changed_fields or ()))
    clean_actor = str(actor or "web")
    legacy_to_migrate = {}
    applied_resync = {"epoch": None}
    ledger_path = _path(username)

    def apply(raw_state):
        state = _ensure_state(raw_state, ledger_path)
        pending = _read_pending_resync(username)
        applied_resync["epoch"] = _apply_pending_resync(state, pending)
        if _is_tx_applied(state, tx_id, event_id):
            return state
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
        state["epoch"] = state["epoch"] or uuid4().hex
        state["preferences_version"] = int(state.get("preferences_version", 0)) + 1
        state["sequence"] += 1
        ev = {
            "seq": state["sequence"],
            "type": "preferences_updated",
            "entity_type": "preferences",
            "id": "preferences:agent",
            "entity_id": "preferences:agent",
            "source": "system",
            "at": datetime.now(timezone.utc).isoformat(),
            "actor": clean_actor,
            "preferences_version": state["preferences_version"],
            "changed_fields": fields,
        }
        if tx_id:
            ev["tx_id"] = str(tx_id)
        if event_id:
            ev["event_id"] = str(event_id)
        elif tx_id:
            ev["event_id"] = f"{tx_id}:0"
        state["events"].append(ev)
        _mark_tx_applied(state, tx_id)
        state["events"] = state["events"][-MAX_EVENTS:]
        return state

    try:
        result = locked_json_update(ledger_path, _empty(), apply)["preferences_version"]
    except Exception as exc:
        _fail_ledger_write(username, "record_preferences_updated", exc)
    if applied_resync["epoch"]:
        _clear_pending_resync(username, applied_resync["epoch"])
    if legacy_to_migrate:
        _finalize_legacy_snapshot_split(username, ledger_path, legacy_to_migrate)
    return result


def record_batch(username, events, *, tx_id=None):
    """Atomically write 1..N ledger events in ONE update, strictly idempotent by tx_id/event_id."""
    if not events:
        return []
    action_to_event = {
        "complete": "assignment_completed",
        "uncomplete": "assignment_reopened",
        "hide": "assignment_ignored",
        "unhide": "assignment_reopened",
        "delete": "assignment_removed",
    }
    prepared = []
    needs_snaps = False
    for idx, raw_spec in enumerate(events):
        if not isinstance(raw_spec, dict):
            raise ValueError("Batch ledger item must be a dict")
        spec = dict(raw_spec)
        kind = spec.get("kind") or ("entity" if "entity_type" in spec else "raw")
        item_tx_id = spec.get("tx_id") or tx_id
        item_event_id = spec.get("event_id") or (f"{item_tx_id}:{idx}" if item_tx_id else None)
        if kind == "entity":
            base = _prepare_entity_event_fields(
                spec["entity_type"],
                spec["action"],
                spec["entity_id"],
                spec.get("payload"),
                actor=spec.get("actor", "web"),
            )
            prepared.append(("entity", base, item_tx_id, item_event_id))
        elif kind == "local_state":
            source = spec["source"]
            raw_id = spec["raw_id"]
            action = spec.get("action")
            note = spec.get("note")
            event_kind = action_to_event.get(action)
            if not event_kind and note is None:
                continue
            meta = spec.get("item_meta") if isinstance(spec.get("item_meta"), dict) else {}
            if not (meta.get("title") and meta.get("course") and ("due_ts" in meta or "due_at" in meta)):
                needs_snaps = True
            prepared.append(("local_state", {
                "source": source,
                "raw_id": raw_id,
                "action": action,
                "event_kind": event_kind,
                "note": note,
                "meta": meta,
                "actor": str(spec.get("actor") or "web"),
            }, item_tx_id, item_event_id))
        elif kind == "preferences":
            fields = sorted(str(f) for f in (spec.get("changed_fields") or ()))
            prepared.append(("preferences", {
                "changed_fields": fields,
                "actor": str(spec.get("actor") or "web"),
            }, item_tx_id, item_event_id))
        elif kind == "raw":
            raw_ev = dict(spec.get("event") or {})
            if not raw_ev.get("type"):
                raise ValueError("Raw batch event requires 'type'")
            prepared.append(("raw", raw_ev, item_tx_id, item_event_id))
        else:
            raise ValueError(f"Unsupported batch ledger event kind: {kind}")

    if not prepared:
        return []

    ledger_path = _path(username)
    try:
        snaps_cache = _load_snapshots_store(username) if needs_snaps else {}
    except Exception as exc:
        _fail_ledger_write(username, "record_batch:load_snapshots", exc)

    emitted: list[dict] = []
    legacy_to_migrate = {}
    applied_resync = {"epoch": None}

    def apply(raw_state):
        state = _ensure_state(raw_state, ledger_path)
        pending = _read_pending_resync(username)
        applied_resync["epoch"] = _apply_pending_resync(state, pending)
        if tx_id and _is_tx_applied(state, tx_id):
            emitted[:] = _find_applied_events(state, tx_id=tx_id)
            return state
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
        state["epoch"] = state["epoch"] or uuid4().hex
        batch_out = []
        now_utc = datetime.now(timezone.utc).isoformat()
        prior_applied_tx_ids = set(state.get("applied_tx_ids", ()))
        applied_item_tx_ids: list[str] = []

        for kind, info, item_tx_id, item_event_id in prepared:
            if (item_tx_id and item_tx_id in prior_applied_tx_ids) or _is_tx_applied(state, None, item_event_id):
                batch_out.extend(_find_applied_events(state, tx_id=item_tx_id, event_id=item_event_id))
                continue
            if kind == "entity":
                state["sequence"] += 1
                ev = {**info, "seq": state["sequence"], "at": now_utc}
            elif kind == "local_state":
                source = info["source"]
                item_id = assignment_id(source, info["raw_id"])
                eid = canonical_entity_id("platform_assignment", item_id, source=source)
                meta = info["meta"]
                local_snap = {}
                plat_snap = snaps_cache.get(source)
                if not isinstance(plat_snap, dict) and isinstance(state.get("snapshots"), dict):
                    plat_snap = state["snapshots"].get(source)
                if isinstance(plat_snap, dict) and isinstance(plat_snap.get("items"), dict):
                    local_snap = plat_snap["items"].get(item_id, {})
                base = {
                    "id": item_id,
                    "entity_id": eid,
                    "canonical_ref": item_id,
                    "title": meta.get("title") or local_snap.get("title"),
                    "course": meta.get("course") or local_snap.get("course"),
                    "due_at": meta.get("due_ts") if "due_ts" in meta else meta.get("due_at", local_snap.get("due_ts")),
                    "url": meta.get("url") or local_snap.get("url"),
                }
                item_type = meta.get("item_type") or local_snap.get("item_type")
                if item_type is not None:
                    base["item_type"] = item_type
                remote_status = meta.get("remote_status") or local_snap.get("remote_status")
                if remote_status is not None:
                    base["remote_status"] = remote_status
                state["sequence"] += 1
                ev_type = info["event_kind"] or "assignment_note_updated"
                extra = {"note": info["note"]} if info["note"] is not None else {}
                ev = {
                    "seq": state["sequence"],
                    "type": ev_type,
                    "source": source,
                    "at": now_utc,
                    "actor": info["actor"],
                    **base,
                    **extra,
                }
            elif kind == "preferences":
                state["preferences_version"] = int(state.get("preferences_version", 0)) + 1
                state["sequence"] += 1
                ev = {
                    "seq": state["sequence"],
                    "type": "preferences_updated",
                    "entity_type": "preferences",
                    "id": "preferences:agent",
                    "entity_id": "preferences:agent",
                    "source": "system",
                    "at": now_utc,
                    "actor": info["actor"],
                    "preferences_version": state["preferences_version"],
                    "changed_fields": info["changed_fields"],
                }
            else:
                state["sequence"] += 1
                ev = {**info, "seq": state["sequence"], "at": info.get("at") or now_utc}

            if item_tx_id:
                ev["tx_id"] = str(item_tx_id)
                if str(item_tx_id) not in applied_item_tx_ids:
                    applied_item_tx_ids.append(str(item_tx_id))
            if item_event_id:
                ev["event_id"] = str(item_event_id)
            state["events"].append(ev)
            batch_out.append(dict(ev))

        _mark_tx_applied(state, tx_id)
        for item_tx in applied_item_tx_ids:
            _mark_tx_applied(state, item_tx)
        state["events"] = state["events"][-MAX_EVENTS:]
        emitted[:] = batch_out
        return state

    try:
        locked_json_update(ledger_path, _empty(), apply)
    except Exception as exc:
        _fail_ledger_write(username, f"record_batch:{len(prepared)}", exc)
    if applied_resync["epoch"]:
        _clear_pending_resync(username, applied_resync["epoch"])
    if legacy_to_migrate:
        _finalize_legacy_snapshot_split(username, ledger_path, legacy_to_migrate)
    return emitted


def emit_batch(username, events, *, tx_id=None):
    """Guarded batch ledger emitter that marks resync-required and raises on failure."""
    try:
        return record_batch(username, events, tx_id=tx_id)
    except Exception as exc:
        _fail_ledger_write(username, "batch", exc)


def emit_entity_event(username, entity_type, action, entity_id, payload=None, *, actor="web", tx_id=None, event_id=None):
    """Guarded entity event emitter that marks resync-required and raises on failure."""
    try:
        kwargs = {"actor": actor}
        if tx_id is not None:
            kwargs["tx_id"] = tx_id
        if event_id is not None:
            kwargs["event_id"] = event_id
        return record_entity_event(username, entity_type, action, entity_id, payload, **kwargs)
    except Exception as exc:
        _fail_ledger_write(username, f"entity:{entity_type}:{action}", exc)


def emit_local_state(
    username,
    source,
    raw_id,
    *,
    action=None,
    note=None,
    item_meta=None,
    actor="web",
    tx_id=None,
    event_id=None,
):
    """Guarded local platform state emitter that marks resync-required and raises on failure."""
    try:
        kwargs = {"action": action, "note": note, "item_meta": item_meta, "actor": actor}
        if tx_id is not None:
            kwargs["tx_id"] = tx_id
        if event_id is not None:
            kwargs["event_id"] = event_id
        return record_local_state(username, source, raw_id, **kwargs)
    except Exception as exc:
        _fail_ledger_write(username, f"local_state:{source}:{action or 'note'}", exc)


def emit_platform_sync(username, source, status, *, successful=False, attempt=False, actor="system", tx_id=None):
    """Guarded platform sync ledger emitter that marks resync-required and raises on failure."""
    try:
        kwargs = {"successful": successful, "attempt": attempt, "actor": actor}
        if tx_id is not None:
            kwargs["tx_id"] = tx_id
        return record(username, source, status, **kwargs)
    except Exception as exc:
        _fail_ledger_write(username, f"platform_sync:{source}", exc)


def emit_preferences_updated(username, changed_fields=None, *, actor="web", tx_id=None, event_id=None):
    """Guarded preferences ledger emitter that marks resync-required and raises on failure."""
    try:
        kwargs = {"actor": actor}
        if tx_id is not None:
            kwargs["tx_id"] = tx_id
        if event_id is not None:
            kwargs["event_id"] = event_id
        return record_preferences_updated(username, changed_fields, **kwargs)
    except Exception as exc:
        _fail_ledger_write(username, "preferences_updated", exc)


def clear_platform(username, source):
    path = _path(username)
    snap_path = _snapshots_path(username)
    if path.exists():
        applied_resync = {"epoch": None}

        def remove(raw_state):
            state = _ensure_state(raw_state, path)
            pending = _read_pending_resync(username)
            applied_resync["epoch"] = _apply_pending_resync(state, pending)
            for field in ("snapshots", "health", "stamps"):
                state[field].pop(source, None)
            state["events"] = [event for event in state["events"] if event["source"] != source]
            return state

        try:
            locked_json_update(path, _empty(), remove)
        except Exception as exc:
            _fail_ledger_write(username, f"clear_platform:{source}", exc)
        if applied_resync["epoch"]:
            _clear_pending_resync(username, applied_resync["epoch"])

    if snap_path.exists():
        def remove_snap(raw_snaps):
            if not isinstance(raw_snaps, dict):
                raise JsonFileCorruptionError(snap_path)
            snaps = dict(raw_snaps)
            snaps.pop(source, None)
            return snaps

        try:
            locked_json_update(snap_path, {}, remove_snap)
        except Exception as exc:
            _fail_ledger_write(username, f"clear_platform_snapshots:{source}", exc)


def read_change_window(username):
    """Read one validated, bounded ledger window with the shared WAL recovery rules."""
    from contextlib import nullcontext

    wal_ledger_unrecovered = False
    path = _path(username)
    try:
        import tx_wal
        wal_ledger_unrecovered = not tx_wal.ensure_recovered(username, suppress_ledger_error=True)
    except JsonFileCorruptionError:
        raise

    read_guard = tx_wal.skip_wal_recovery(path.parent) if wal_ledger_unrecovered else nullcontext()
    with read_guard:
        pending = _read_pending_resync(username)
        state = _ensure_state(read_json_file(path, _empty()), path)
        if pending and not wal_ledger_unrecovered:
            applied = {"epoch": None}
            try:
                def flush_resync(raw_state):
                    st = _ensure_state(raw_state, path)
                    current_pending = _read_pending_resync(username)
                    applied["epoch"] = _apply_pending_resync(st, current_pending)
                    return st

                state = locked_json_update(path, _empty(), flush_resync)
                if applied["epoch"]:
                    _clear_pending_resync(username, applied["epoch"])
            except JsonFileCorruptionError:
                raise
            except Exception:
                current_pending = _read_pending_resync(username) or pending
                state = dict(state)
                _apply_pending_resync(state, current_pending)
        elif pending and wal_ledger_unrecovered:
            state = dict(state)
            _apply_pending_resync(state, pending)
    return state, wal_ledger_unrecovered


def changes(username, cursor=None, limit=100, *, visible=None):
    state, wal_ledger_unrecovered = read_change_window(username)
    epoch = state["epoch"] or "initial"
    latest = state["sequence"]
    prefs_ver = int(state.get("preferences_version", 0))
    current = f"{epoch}:{latest}"
    if cursor is None:
        return {"cursor": current, "has_changes": False, "has_more": False,
                "preferences_version": prefs_ver, "events": []}
    if wal_ledger_unrecovered:
        return {"cursor": current, "has_changes": False, "has_more": False,
                "resync_required": True, "resync_reason": "ledger_recovery_failed",
                "preferences_version": prefs_ver, "events": []}
    prefix, _, number = cursor.partition(":")
    if prefix == "initial" and number == "0":
        prefix = epoch
    if prefix != epoch or not number.isascii() or not number.isdecimal() or len(number) > 18:
        return {"cursor": current, "has_changes": False, "has_more": False,
                "resync_required": True, "preferences_version": prefs_ver, "events": []}
    position = int(number)
    oldest = state["events"][0]["seq"] if state["events"] else latest + 1
    if not oldest - 1 <= position <= latest:
        return {"cursor": current, "has_changes": False, "has_more": False,
                "resync_required": True, "preferences_version": prefs_ver, "events": []}
    batch = []
    returned = latest
    for event in state["events"]:
        if event["seq"] <= position or (visible is not None and not visible(event)):
            continue
        if len(batch) == limit:
            returned = event["seq"] - 1
            break
        batch.append(event)
    return {"cursor": f"{epoch}:{returned}", "has_changes": bool(batch),
            "has_more": returned < latest, "preferences_version": prefs_ver, "events": batch}
