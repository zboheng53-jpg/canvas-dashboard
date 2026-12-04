"""Per-account change cursor over successful snapshots and connection transitions."""
from datetime import datetime, timezone
from uuid import uuid4

import user_paths
from storage import locked_json_update, read_json_file

MAX_EVENTS = 512


def _path(username):
    return user_paths.user_dir(username) / "agent_changes.json"


def _empty():
    return {"epoch": None, "sequence": 0, "events": [], "snapshots": {}, "health": {}, "stamps": {}}


def assignment_id(source, raw_id):
    value = str(raw_id)
    return value if value.startswith(f"{source}:") else f"{source}:{value}"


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
        result[key] = {field: item.get(field) for field in ("title", "course", "due_ts", "url", "description")}
    return result


def _health(status):
    connection = status["connection_state"]
    if connection in {"unconfigured", "disconnected", "needs_reauth"}:
        return connection
    if status["consecutive_failures"] >= 2:
        return "stale"
    return "connected"


def record(username, source, status, *, successful=False, attempt=False):
    # Snapshot before taking the ledger lock. The status stamp rejects out-of-order attempts.
    snapshot = _snapshot(username, source) if successful else None
    stamp = max((status.get(field) or "" for field in (
        "last_attempt_at", "connected_at", "disconnected_at"
    )), default="")
    health = _health(status)

    def apply(state):
        if stamp and stamp < state["stamps"].get(source, ""):
            return state
        if attempt and stamp == state["stamps"].get(source):
            return state
        state["epoch"] = state["epoch"] or uuid4().hex
        state["stamps"][source] = stamp

        def emit(kind, **fields):
            state["sequence"] += 1
            state["events"].append({
                "seq": state["sequence"], "type": kind, "source": source,
                "at": datetime.now(timezone.utc).isoformat(), **fields,
            })

        prior_health = state["health"].get(source)
        state["health"][source] = health
        if prior_health != health:
            if health in {"needs_reauth", "stale"} or (health == "disconnected" and prior_health):
                emit("platform_offline", state=health)
            if prior_health in {"needs_reauth", "stale", "disconnected"} and successful:
                emit("platform_recovered")
        if snapshot is not None:
            platform = state["snapshots"].get(source)
            if platform is None:
                state["snapshots"][source] = {"items": snapshot, "missing": {}}
            else:
                previous = platform["items"]
                missing = platform["missing"]
                for item_id, item in snapshot.items():
                    previous_item = previous.get(item_id)
                    event_item = {key: item[key] for key in ("title", "course", "url")}
                    if previous_item is None:
                        emit("assignment_added", id=item_id, due_at=item["due_ts"], **event_item)
                    else:
                        if previous_item["due_ts"] != item["due_ts"]:
                            emit("deadline_changed", id=item_id, old_due_at=previous_item["due_ts"], due_at=item["due_ts"], **event_item)
                        if any(previous_item[key] != item[key] for key in ("title", "course", "description", "url")):
                            emit("assignment_changed", id=item_id, **event_item)
                    previous[item_id] = item
                    missing.pop(item_id, None)
                # An empty feed is ambiguous, even when the transport reports success.
                if snapshot:
                    for item_id in previous.keys() - snapshot.keys():
                        missing[item_id] = missing.get(item_id, 0) + 1
                        if missing[item_id] >= 2:
                            item = previous.pop(item_id)
                            emit("assignment_removed", id=item_id, title=item["title"], course=item["course"], url=item["url"])
                            del missing[item_id]
                else:
                    missing.clear()
        state["events"] = state["events"][-MAX_EVENTS:]
        return state

    locked_json_update(_path(username), _empty(), apply)


def clear_platform(username, source):
    path = _path(username)
    if not path.exists():
        return

    def remove(state):
        for field in ("snapshots", "health", "stamps"):
            state[field].pop(source, None)
        state["events"] = [event for event in state["events"] if event["source"] != source]
        return state

    locked_json_update(path, _empty(), remove)


def changes(username, cursor=None, limit=100):
    state = read_json_file(_path(username), _empty())
    epoch = state["epoch"] or "initial"
    latest = state["sequence"]
    current = f"{epoch}:{latest}"
    if cursor is None:
        return {"cursor": current, "has_changes": False, "events": []}
    prefix, _, number = cursor.partition(":")
    if prefix == "initial" and number == "0":
        prefix = epoch
    if prefix != epoch or not number.isascii() or not number.isdecimal() or len(number) > 18:
        return {"cursor": current, "has_changes": False, "resync_required": True, "events": []}
    position = int(number)
    oldest = state["events"][0]["seq"] if state["events"] else latest + 1
    if not oldest - 1 <= position <= latest:
        return {"cursor": current, "has_changes": False, "resync_required": True, "events": []}
    batch = [event for event in state["events"] if event["seq"] > position][:limit]
    returned = batch[-1]["seq"] if batch else latest
    return {"cursor": f"{epoch}:{returned}", "has_changes": bool(batch),
            "has_more": returned < latest, "events": batch}
