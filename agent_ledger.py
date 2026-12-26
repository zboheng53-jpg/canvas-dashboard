"""Per-account change cursor over platform snapshots, local state transitions, and preferences.

Large 6-platform snapshots live in a separate `agent_snapshots.json` file so
lightweight todo/state mutations only rewrite the tiny `agent_changes.json` ledger.
"""
from datetime import datetime, timezone
from uuid import uuid4

import user_paths
from storage import locked_json_update, read_json_file

MAX_EVENTS = 512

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


def _empty():
    return {
        "epoch": None,
        "sequence": 0,
        "preferences_version": 0,
        "events": [],
        "snapshots": {},
        "health": {},
        "stamps": {},
    }


def assignment_id(source, raw_id):
    value = str(raw_id)
    return value if value.startswith(f"{source}:") else f"{source}:{value}"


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


def _snapshot(username, source):
    cached = read_json_file(user_paths.user_dir(username) / f"{source}_cache.json", None)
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
            for field in ("title", "course", "due_ts", "url", "description", "item_type", "remote_status")
        }
    return result


def _health(status):
    connection = status["connection_state"]
    if connection in {"unconfigured", "disconnected", "needs_reauth"}:
        return connection
    if status["consecutive_failures"] >= 2:
        return "stale"
    return "connected"


def _ensure_state(state):
    defaults = _empty()
    if not isinstance(state, dict):
        return defaults
    for key, val in defaults.items():
        if key not in state or state[key] is None and key in {"events", "snapshots", "health", "stamps"}:
            state[key] = val
    return state


def _load_snapshots_store(username):
    raw = read_json_file(_snapshots_path(username), {})
    return raw if isinstance(raw, dict) else {}


def _migrate_legacy_snapshots(username, legacy_snapshots):
    """Merge any legacy snapshots embedded in agent_changes.json into agent_snapshots.json."""
    if not isinstance(legacy_snapshots, dict) or not legacy_snapshots:
        return

    def merge(current):
        merged = dict(current) if isinstance(current, dict) else {}
        for src, data in legacy_snapshots.items():
            if src not in merged and isinstance(data, dict):
                merged[src] = data
        return merged

    locked_json_update(_snapshots_path(username), {}, merge)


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


def record(username, source, status, *, successful=False, attempt=False, actor="system"):
    # Snapshot before taking the ledger lock. The status stamp rejects out-of-order attempts.
    snapshot = _snapshot(username, source) if successful else None
    stamp = max((status.get(field) or "" for field in (
        "last_attempt_at", "connected_at", "disconnected_at"
    )), default="")
    health = _health(status)
    clean_actor = str(actor or "system")

    existing_snaps = _load_snapshots_store(username) if snapshot is not None else {}
    pending_snapshot_update = {}
    legacy_to_migrate = {}

    def apply(raw_state):
        state = _ensure_state(raw_state)
        if stamp and stamp < state["stamps"].get(source, ""):
            return state
        if attempt and stamp == state["stamps"].get(source):
            return state
        state["epoch"] = state["epoch"] or uuid4().hex
        state["stamps"][source] = stamp

        # Smoothly split out any legacy snapshots still inside agent_changes.json.
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
            state["snapshots"] = {}

        def emit(kind, **fields):
            state["sequence"] += 1
            state["events"].append({
                "seq": state["sequence"], "type": kind, "source": source,
                "at": datetime.now(timezone.utc).isoformat(), "actor": clean_actor, **fields,
            })

        prior_health = state["health"].get(source)
        state["health"][source] = health
        if prior_health != health:
            if health in {"needs_reauth", "stale"} or (health == "disconnected" and prior_health):
                emit("platform_offline", state=health)
            if prior_health in {"needs_reauth", "stale", "disconnected"} and successful:
                emit("platform_recovered")
        if snapshot is not None:
            platform = existing_snaps.get(source)
            if platform is None and source in legacy_to_migrate:
                platform = legacy_to_migrate.get(source)
            if not isinstance(platform, dict):
                pending_snapshot_update["value"] = {"items": dict(snapshot), "missing": {}}
            else:
                previous = dict(platform.get("items") or {})
                missing = dict(platform.get("missing") or {})
                for item_id, item in snapshot.items():
                    previous_item = previous.get(item_id)
                    event_item = {key: item[key] for key in ("title", "course", "url")}
                    if item.get("item_type") is not None:
                        event_item["item_type"] = item["item_type"]
                    if item.get("remote_status") is not None:
                        event_item["remote_status"] = item["remote_status"]
                    eid = canonical_entity_id("platform_assignment", item_id, source=source)
                    if previous_item is None:
                        emit("assignment_added", id=item_id, entity_id=eid, due_at=item["due_ts"], **event_item)
                    else:
                        if previous_item["due_ts"] != item["due_ts"]:
                            emit(
                                "deadline_changed",
                                id=item_id,
                                entity_id=eid,
                                old_due_at=previous_item["due_ts"],
                                due_at=item["due_ts"],
                                **event_item,
                            )
                        if any(previous_item[key] != item[key] for key in ("title", "course", "description", "url")):
                            emit("assignment_changed", id=item_id, entity_id=eid, due_at=item["due_ts"], **event_item)
                    previous[item_id] = item
                    missing.pop(item_id, None)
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
                            emit(
                                "assignment_removed",
                                id=item_id,
                                entity_id=eid,
                                title=item["title"],
                                course=item["course"],
                                url=item["url"],
                                **removed_extra,
                            )
                            del missing[item_id]
                else:
                    missing.clear()
                pending_snapshot_update["value"] = {"items": previous, "missing": missing}
        state["events"] = state["events"][-MAX_EVENTS:]
        return state

    locked_json_update(_path(username), _empty(), apply)
    if legacy_to_migrate or "value" in pending_snapshot_update:
        def save_snapshots(current):
            snaps = dict(current) if isinstance(current, dict) else {}
            for src, data in legacy_to_migrate.items():
                if src not in snaps and isinstance(data, dict):
                    snaps[src] = data
            if "value" in pending_snapshot_update:
                snaps[source] = pending_snapshot_update["value"]
            return snaps

        locked_json_update(_snapshots_path(username), {}, save_snapshots)


def record_local_state(username, source, raw_id, *, action=None, note=None, item_meta=None, actor="web"):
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

    # Only read agent_snapshots.json if metadata is incomplete; never rewrite it here.
    needs_snap = not (meta.get("title") and meta.get("course") and ("due_ts" in meta or "due_at" in meta))
    snap_item = _lookup_snapshot_item(username, source, item_id) if needs_snap else {}
    legacy_to_migrate = {}

    def apply(raw_state):
        state = _ensure_state(raw_state)
        state["epoch"] = state["epoch"] or uuid4().hex
        local_snap = snap_item
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
            if not local_snap:
                local_snap = (state["snapshots"].get(source) or {}).get("items", {}).get(item_id, {})
            state["snapshots"] = {}
        base = {
            "id": item_id,
            "entity_id": eid,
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
            state["events"].append({
                "seq": state["sequence"], "type": kind, "source": source,
                "at": datetime.now(timezone.utc).isoformat(), "actor": clean_actor, **base, **extra,
            })

        if event_kind:
            emit(event_kind, **({"note": note} if note is not None else {}))
        elif note is not None:
            emit("assignment_note_updated", note=note)
        state["events"] = state["events"][-MAX_EVENTS:]
        return state

    locked_json_update(_path(username), _empty(), apply)
    if legacy_to_migrate:
        _migrate_legacy_snapshots(username, legacy_to_migrate)


def record_entity_event(username, entity_type, action, entity_id, payload=None, *, actor="web"):
    """Record a full-entity change event with actor attribution in the account change ledger."""
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"Unsupported ledger entity_type: {entity_type}")
    clean_action = str(action or "").strip()
    if not clean_action:
        raise ValueError("Ledger action is required")
    clean_actor = str(actor or "web")
    data = dict(payload) if isinstance(payload, dict) else {}
    source = str(data.pop("source", None) or _ENTITY_SOURCE[entity_type])
    canon_id = canonical_entity_id(entity_type, entity_id, source=source)
    event_type = clean_action if clean_action.startswith(f"{entity_type}_") else f"{entity_type}_{clean_action}"
    emitted = {}
    legacy_to_migrate = {}

    def apply(raw_state):
        state = _ensure_state(raw_state)
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
            state["snapshots"] = {}
        state["epoch"] = state["epoch"] or uuid4().hex
        state["sequence"] += 1
        event = {
            **data,
            "seq": state["sequence"],
            "type": event_type,
            "entity_type": entity_type,
            "action": clean_action,
            "id": canon_id,
            "entity_id": canon_id,
            "source": source,
            "at": datetime.now(timezone.utc).isoformat(),
            "actor": clean_actor,
        }
        state["events"].append(event)
        state["events"] = state["events"][-MAX_EVENTS:]
        emitted.clear()
        emitted.update(event)
        return state

    locked_json_update(_path(username), _empty(), apply)
    if legacy_to_migrate:
        _migrate_legacy_snapshots(username, legacy_to_migrate)
    return emitted


def record_preferences_updated(username, changed_fields=None, *, actor="web"):
    """Bump preferences version and emit a change event so polling PAs reload rules."""
    fields = sorted(str(f) for f in (changed_fields or ()))
    clean_actor = str(actor or "web")
    legacy_to_migrate = {}

    def apply(raw_state):
        state = _ensure_state(raw_state)
        if state.get("snapshots"):
            legacy_to_migrate.update(state["snapshots"])
            state["snapshots"] = {}
        state["epoch"] = state["epoch"] or uuid4().hex
        state["preferences_version"] = int(state.get("preferences_version", 0)) + 1
        state["sequence"] += 1
        state["events"].append({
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
        })
        state["events"] = state["events"][-MAX_EVENTS:]
        return state

    result = locked_json_update(_path(username), _empty(), apply)["preferences_version"]
    if legacy_to_migrate:
        _migrate_legacy_snapshots(username, legacy_to_migrate)
    return result


def clear_platform(username, source):
    path = _path(username)
    snap_path = _snapshots_path(username)
    if path.exists():
        def remove(raw_state):
            state = _ensure_state(raw_state)
            for field in ("snapshots", "health", "stamps"):
                state[field].pop(source, None)
            state["events"] = [event for event in state["events"] if event["source"] != source]
            return state

        locked_json_update(path, _empty(), remove)

    if snap_path.exists():
        def remove_snap(raw_snaps):
            snaps = dict(raw_snaps) if isinstance(raw_snaps, dict) else {}
            snaps.pop(source, None)
            return snaps

        locked_json_update(snap_path, {}, remove_snap)


def changes(username, cursor=None, limit=100):
    state = _ensure_state(read_json_file(_path(username), _empty()))
    epoch = state["epoch"] or "initial"
    latest = state["sequence"]
    prefs_ver = int(state.get("preferences_version", 0))
    current = f"{epoch}:{latest}"
    if cursor is None:
        return {"cursor": current, "has_changes": False, "has_more": False,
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
    batch = [event for event in state["events"] if event["seq"] > position][:limit]
    returned = batch[-1]["seq"] if batch else latest
    return {"cursor": f"{epoch}:{returned}", "has_changes": bool(batch),
            "has_more": returned < latest, "preferences_version": prefs_ver, "events": batch}
