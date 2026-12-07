"""Shared helpers for platform item state and todo responses."""
from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Callable

from storage import locked_json_update, read_json_file, write_json_file

STATE_KEYS = ("hidden", "highlighted", "deleted", "completed")
DEFAULT_STATE = {"hidden": [], "highlighted": [], "deleted": [], "completed": [], "overrides": {}}
VALID_STATE_ACTIONS = {"hide", "unhide", "highlight", "unhighlight", "delete", "undelete", "complete", "uncomplete"}
VALID_TRACKING_STATES = frozenset({"active", "snoozed", "someday"})
_KNOWN_PLATFORMS = frozenset({"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"})


CST = timezone(timedelta(hours=8))


def _parse_due_datetime(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    if len(raw) == 10:
        try:
            d = datetime.strptime(raw, "%Y-%m-%d").date()
            return datetime.combine(d, datetime.max.time().replace(microsecond=0), tzinfo=CST)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=CST)
        return dt.astimezone(CST)
    except (ValueError, TypeError):
        return None


def is_completed_expired(raw_ts: str | None, retention_days: int | None, now: datetime | None = None) -> bool:
    """Return True when a completion/fallback timestamp is older than retention_days."""
    if retention_days is None or retention_days <= 0 or not raw_ts:
        return False
    dt = _parse_due_datetime(raw_ts)
    if dt is None:
        return False
    if now is None:
        now_cst = datetime.now(CST)
    elif now.tzinfo is None:
        now_cst = now.replace(tzinfo=CST)
    else:
        now_cst = now.astimezone(CST)
    return dt < (now_cst - timedelta(days=retention_days))


def _normalize_tracking_entry(raw_entry) -> dict | None:
    if not isinstance(raw_entry, dict):
        return None
    t_state = raw_entry.get("tracking_state")
    if t_state not in VALID_TRACKING_STATES:
        t_state = "active"
    snooze = raw_entry.get("snooze_until")
    if t_state == "snoozed" and isinstance(snooze, str) and snooze.strip():
        snooze = snooze.strip()
    else:
        snooze = None
    reviewed = raw_entry.get("last_reviewed_at")
    reviewed = reviewed.strip() if isinstance(reviewed, str) and reviewed.strip() else None
    entry = {
        "tracking_state": t_state,
        "snooze_until": snooze,
        "last_reviewed_at": reviewed,
    }
    if t_state == "active" and snooze is None and reviewed is None:
        return None
    return entry


def normalize_state(state: dict | None, id_type: Callable = str) -> dict:
    raw = state or {}
    normalized = {
        key: [id_type(item) for item in raw.get(key, [])]
        for key in STATE_KEYS
    }
    overrides = raw.get("overrides", {})
    normalized["overrides"] = {
        str(item_id): {field: value for field, value in patch.items() if field in {"title", "due_ts"}}
        for item_id, patch in overrides.items()
        if isinstance(patch, dict)
    } if isinstance(overrides, dict) else {}
    if raw.get("notes"):
        normalized["notes"] = raw["notes"]
    if raw.get("completed_items"):
        normalized["completed_items"] = raw["completed_items"]
    if isinstance(raw.get("completed_at"), dict):
        completed_at = {
            str(item_id): ts.strip()
            for item_id, ts in raw["completed_at"].items()
            if isinstance(ts, str) and ts.strip()
        }
        if completed_at:
            normalized["completed_at"] = completed_at
    if raw.get("completed_archived"):
        archived = list(dict.fromkeys(id_type(item) for item in raw["completed_archived"]))
        if archived:
            normalized["completed_archived"] = archived
    if raw.get("expired_deleted"):
        normalized["expired_deleted"] = [id_type(item) for item in raw["expired_deleted"]]
    if isinstance(raw.get("tracking"), dict):
        tracking = {}
        for item_id, entry in raw["tracking"].items():
            clean = _normalize_tracking_entry(entry)
            if clean is not None:
                tracking[str(item_id)] = clean
        if tracking:
            normalized["tracking"] = tracking
    return normalized


class PlatformStateStore:
    def __init__(self, state_path: Callable[[str], Path], id_type: Callable = str, *, cache_filename=None):
        self._state_path = state_path
        self._id_type = id_type
        self._cache_filename = cache_filename

    def load(self, username: str) -> dict:
        return normalize_state(read_json_file(self._state_path(username), DEFAULT_STATE.copy()), self._id_type)

    def save(self, username: str, state: dict) -> dict:
        normalized = normalize_state(state, self._id_type)
        def apply(raw):
            old = normalize_state(raw, self._id_type)
            permanent = set(old.get("expired_deleted", []))
            permanent.update(normalized.get("expired_deleted", []))
            if permanent:
                normalized["expired_deleted"] = sorted(permanent)
                normalized["deleted"] = list(dict.fromkeys(normalized["deleted"] + sorted(permanent)))
            if old.get("notes"):
                normalized["notes"] = old["notes"]
            if old.get("tracking") and "tracking" not in normalized:
                normalized["tracking"] = old["tracking"]
            if old.get("completed_items"):
                completed_ids = {str(item_id) for item_id in normalized["completed"]}
                normalized["completed_items"] = {key: value for key, value in old["completed_items"].items() if key in completed_ids}
            active_done_ids = set(normalized["completed"]) | set(normalized["hidden"])
            active_done_keys = {str(item_id) for item_id in active_done_ids}
            if old.get("completed_at") and "completed_at" not in normalized:
                kept_at = {k: v for k, v in old["completed_at"].items() if k in active_done_keys}
                if kept_at:
                    normalized["completed_at"] = kept_at
            if old.get("completed_archived") and "completed_archived" not in normalized:
                kept_archived = [item for item in old["completed_archived"] if item in active_done_ids]
                if kept_archived:
                    normalized["completed_archived"] = kept_archived
            return normalized
        return locked_json_update(self._state_path(username), DEFAULT_STATE.copy(), apply)

    def update(self, username: str, action: str, item_id, *, note=None, exclusive=False, actor: str = "web") -> dict:
        item_id = self._id_type(item_id)
        snapshot = None
        path = self._state_path(username)
        source_name = path.name[:-len("_state.json")] if path.name.endswith("_state.json") else None
        cache_name = self._cache_filename or (f"{source_name}_cache.json" if source_name else None)
        if cache_name and (action in {"complete", "uncomplete", "hide", "unhide", "delete"} or note is not None):
            cached = read_json_file(path.with_name(cache_name), [])
            rows = cached.get("items", []) if isinstance(cached, dict) else cached
            if isinstance(rows, list):
                snapshot = next((item for item in rows if isinstance(item, dict) and str(item.get("id")) == str(item_id)), None)

        changed_meta = {"action": None, "note": None, "item": snapshot}

        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []):
                return state
            if changed_meta["item"] is None:
                completed_snap = (state.get("completed_items") or {}).get(str(item_id))
                if isinstance(completed_snap, dict):
                    changed_meta["item"] = completed_snap
            if note is not None:
                notes = state.setdefault("notes", {})
                prev_note = notes.get(str(item_id), "")
                if note != prev_note:
                    changed_meta["note"] = note
                if note:
                    notes[str(item_id)] = note
                else:
                    notes.pop(str(item_id), None)
            if exclusive:
                if action in {"complete", "uncomplete"}:
                    state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                if action == "hide":
                    state["completed"] = [existing for existing in state["completed"] if existing != item_id]
                    state.get("completed_items", {}).pop(str(item_id), None)
            if action == "hide":
                if item_id not in state["hidden"]:
                    state["hidden"].append(item_id)
                    changed_meta["action"] = "hide"
                state.setdefault("completed_at", {}).setdefault(str(item_id), datetime.now(CST).isoformat())
                if state.get("completed_archived"):
                    state["completed_archived"] = [x for x in state["completed_archived"] if x != item_id]
                    if not state["completed_archived"]:
                        state.pop("completed_archived", None)
            elif action == "unhide" and item_id in state["hidden"]:
                state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                if state.get("completed_archived"):
                    state["completed_archived"] = [x for x in state["completed_archived"] if x != item_id]
                    if not state["completed_archived"]:
                        state.pop("completed_archived", None)
                if item_id not in state["completed"] and isinstance(state.get("completed_at"), dict):
                    state["completed_at"].pop(str(item_id), None)
                    if not state["completed_at"]:
                        state.pop("completed_at", None)
                changed_meta["action"] = "unhide"
            elif action == "highlight" and item_id not in state["highlighted"]:
                state["highlighted"].append(item_id)
            elif action == "unhighlight":
                state["highlighted"] = [existing for existing in state["highlighted"] if existing != item_id]
            elif action == "delete" and item_id not in state["deleted"]:
                state["deleted"].append(item_id)
                state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                state["highlighted"] = [existing for existing in state["highlighted"] if existing != item_id]
                if state.get("completed_archived"):
                    state["completed_archived"] = [x for x in state["completed_archived"] if x != item_id]
                    if not state["completed_archived"]:
                        state.pop("completed_archived", None)
                if isinstance(state.get("completed_at"), dict):
                    state["completed_at"].pop(str(item_id), None)
                    if not state["completed_at"]:
                        state.pop("completed_at", None)
                changed_meta["action"] = "delete"
            elif action == "undelete":
                state["deleted"] = [existing for existing in state["deleted"] if existing != item_id]
            elif action == "complete":
                now_iso = datetime.now(CST).isoformat()
                if item_id not in state["completed"]:
                    state["completed"].append(item_id)
                    changed_meta["action"] = "complete"
                state.setdefault("completed_at", {})[str(item_id)] = now_iso
                if state.get("completed_archived"):
                    state["completed_archived"] = [x for x in state["completed_archived"] if x != item_id]
                    if not state["completed_archived"]:
                        state.pop("completed_archived", None)
                if snapshot:
                    snap = state.setdefault("completed_items", {}).setdefault(str(item_id), {
                        field: snapshot[field] for field in ("id", "title", "course", "due_ts", "due_str", "type", "url")
                        if field in snapshot
                    })
                    if isinstance(snap, dict):
                        snap["completed_at"] = now_iso
                elif isinstance((state.get("completed_items") or {}).get(str(item_id)), dict):
                    state["completed_items"][str(item_id)]["completed_at"] = now_iso
            elif action == "uncomplete" and item_id in state["completed"]:
                state["completed"] = [existing for existing in state["completed"] if existing != item_id]
                state.get("completed_items", {}).pop(str(item_id), None)
                if not state.get("completed_items"):
                    state.pop("completed_items", None)
                if state.get("completed_archived"):
                    state["completed_archived"] = [x for x in state["completed_archived"] if x != item_id]
                    if not state["completed_archived"]:
                        state.pop("completed_archived", None)
                if item_id not in state["hidden"] and isinstance(state.get("completed_at"), dict):
                    state["completed_at"].pop(str(item_id), None)
                    if not state["completed_at"]:
                        state.pop("completed_at", None)
                changed_meta["action"] = "uncomplete"
            return state

        result = locked_json_update(self._state_path(username), DEFAULT_STATE.copy(), apply_update)
        if source_name in _KNOWN_PLATFORMS and (
            changed_meta["action"] or changed_meta["note"] is not None
        ):
            try:
                import agent_ledger
                agent_ledger.record_local_state(
                    username,
                    source_name,
                    item_id,
                    action=changed_meta["action"],
                    note=changed_meta["note"],
                    item_meta=changed_meta["item"],
                    actor=actor,
                )
            except Exception:
                pass
        return result

    def set_tracking(
        self,
        username: str,
        item_id,
        *,
        tracking_state: str | None = None,
        snooze_until: str | None = None,
        review: bool = False,
        actor: str = "web",
    ) -> dict:
        item_id = self._id_type(item_id)
        key = str(item_id)
        if tracking_state is not None and tracking_state not in VALID_TRACKING_STATES:
            raise ValueError("无效的跟踪状态，仅支持 active、snoozed 或 someday")
        clean_snooze = None
        if snooze_until is not None:
            raw_snooze = str(snooze_until).strip()
            if raw_snooze:
                try:
                    parsed = date.fromisoformat(raw_snooze)
                except ValueError:
                    raise ValueError("暂缓日期须使用 YYYY-MM-DD") from None
                if parsed.isoformat() != raw_snooze:
                    raise ValueError("暂缓日期须使用 YYYY-MM-DD")
                clean_snooze = raw_snooze
            else:
                clean_snooze = ""
        if tracking_state == "snoozed" and not clean_snooze:
            raise ValueError("暂缓状态必须提供 snooze_until（YYYY-MM-DD）")

        path = self._state_path(username)
        source_name = path.name[:-len("_state.json")] if path.name.endswith("_state.json") else None
        change_info = {"changed": False, "entry": None}

        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []):
                return state
            tracking = dict(state.get("tracking") or {})
            prev = tracking.get(key) or {
                "tracking_state": "active",
                "snooze_until": None,
                "last_reviewed_at": None,
            }
            new_state = tracking_state if tracking_state is not None else prev.get("tracking_state", "active")
            if tracking_state is None and clean_snooze:
                new_state = "snoozed"
            if new_state == "snoozed":
                new_snooze = clean_snooze if clean_snooze else prev.get("snooze_until")
                if not new_snooze:
                    raise ValueError("暂缓状态必须提供 snooze_until（YYYY-MM-DD）")
            else:
                new_snooze = None
            new_reviewed = datetime.now(CST).isoformat() if review else prev.get("last_reviewed_at")
            entry = {
                "tracking_state": new_state,
                "snooze_until": new_snooze,
                "last_reviewed_at": new_reviewed,
            }
            change_info["changed"] = entry != prev
            change_info["entry"] = entry
            if new_state == "active" and new_snooze is None and new_reviewed is None:
                tracking.pop(key, None)
            else:
                tracking[key] = entry
            if tracking:
                state["tracking"] = tracking
            else:
                state.pop("tracking", None)
            return state

        result = locked_json_update(path, DEFAULT_STATE.copy(), apply_update)
        if source_name in _KNOWN_PLATFORMS and change_info["changed"] and change_info["entry"]:
            try:
                import agent_ledger
                emit = getattr(agent_ledger, "record_entity_event", None)
                if emit:
                    emit(
                        username,
                        "platform_assignment",
                        "tracking_updated",
                        agent_ledger.assignment_id(source_name, item_id),
                        {"source": source_name, **change_info["entry"]},
                        actor=actor,
                    )
            except Exception:
                pass
        return result

    def update_override(self, username: str, item_id, patch: dict | None = None, restore: bool = False) -> dict:
        item_id = self._id_type(item_id)
        allowed = {field: value for field, value in (patch or {}).items() if field in {"title", "due_ts"}}
        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []):
                return state
            key = str(item_id)
            if restore:
                state["overrides"].pop(key, None)
            elif allowed:
                state["overrides"][key] = {**state["overrides"].get(key, {}), **allowed}
            return state
        return locked_json_update(self._state_path(username), DEFAULT_STATE.copy(), apply_update)

    def archive_completed(self, username: str) -> int:
        """Archive all completed/hidden items from homepage display without deleting state."""
        path = self._state_path(username)
        if not path.exists():
            return 0
        archived_count = {"value": 0}

        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            deleted_set = set(state.get("deleted", []))
            existing_archived = list(state.get("completed_archived") or [])
            archived_set = set(existing_archived)
            targets = [
                item_id
                for item_id in dict.fromkeys(state.get("completed", []) + state.get("hidden", []))
                if item_id not in deleted_set and item_id not in archived_set
            ]
            archived_count["value"] = len(targets)
            if targets:
                state["completed_archived"] = [*existing_archived, *targets]
            return state

        locked_json_update(path, DEFAULT_STATE.copy(), apply_update)
        return archived_count["value"]

    def delete_expired_hidden(self, username: str, expired_ids: list) -> dict:
        if not expired_ids:
            return self.load(username)
        expired_set = set(self._id_type(i) for i in expired_ids)

        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            state["hidden"] = [item for item in state["hidden"] if item not in expired_set]
            for item in expired_set:
                if item not in state["deleted"]:
                    state["deleted"].append(item)
            return state

        return locked_json_update(self._state_path(username), DEFAULT_STATE.copy(), apply_update)

    def archive_completed(self, username: str) -> int:
        """Archive all completed/hidden items from homepage display without deleting state."""
        path = self._state_path(username)
        if not path.exists():
            return 0
        archived_count = {"value": 0}

        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            deleted_set = set(state.get("deleted", []))
            existing_archived = list(state.get("completed_archived") or [])
            archived_set = set(existing_archived)
            targets = [
                item_id
                for item_id in dict.fromkeys(state.get("completed", []) + state.get("hidden", []))
                if item_id not in deleted_set and item_id not in archived_set
            ]
            archived_count["value"] = len(targets)
            if targets:
                state["completed_archived"] = [*existing_archived, *targets]
            return state

        locked_json_update(path, DEFAULT_STATE.copy(), apply_update)
        return archived_count["value"]


def _auto_delete_expired_hidden(items: list[dict], state: dict, now: datetime) -> list:
    expired_ids = []
    if now.tzinfo is None:
        now = now.replace(tzinfo=CST)
    else:
        now = now.astimezone(CST)
    overrides = state.get("overrides", {})
    for item in items:
        item_id = item.get("id")
        if item_id not in state["hidden"]:
            continue
        override = overrides.get(str(item_id), {}) if isinstance(overrides, dict) else {}
        raw_due = override.get("due_ts", item.get("due_ts")) if "due_ts" in override else item.get("due_ts")
        if not raw_due:
            continue
        due_dt = _parse_due_datetime(raw_due)
        if due_dt is None:
            continue
        if due_dt < now:
            expired_ids.append(item_id)
    for item_id in expired_ids:
        if item_id in state["hidden"]:
            state["hidden"].remove(item_id)
        if item_id not in state["deleted"]:
            state["deleted"].append(item_id)
    return expired_ids


def include_completed_items(items, state):
    records = state.get("completed_items", {})
    known = {str(item.get("id")) for item in items}
    return [*items, *(records[key] for item_id in state.get("completed", [])
                      if (key := str(item_id)) in records and key not in known)]


def build_platform_todos_response(
    result: dict,
    state: dict,
    *,
    items_key: str = "data",
    save_state: Callable[[dict], None] | None = None,
    expire_hidden: Callable[[list], None] | None = None,
    now: datetime | None = None,
    auto_delete_expired_hidden: bool = False,
    completed_retention_days: int | None = None,
) -> dict:
    response = dict(result)
    # Callers already loaded state through their typed store (Canvas/好课 use
    # integer IDs; the other platforms use strings).  Do not coerce it again.
    input_state = state or {}
    state = {key: list(input_state.get(key, [])) for key in STATE_KEYS}
    raw_overrides = input_state.get("overrides", {})
    state["overrides"] = raw_overrides if isinstance(raw_overrides, dict) else {}
    items = [dict(item) for item in include_completed_items(response.get(items_key, []), input_state)]
    if auto_delete_expired_hidden and now is not None:
        expired_ids = _auto_delete_expired_hidden(items, state, now)
        if expired_ids:
            if expire_hidden is not None:
                expire_hidden(expired_ids)
            elif save_state is not None:
                save_state(state)

    deleted = set(state["deleted"])
    completed = set(state["completed"])
    hidden = set(state["hidden"])
    archived = set(input_state.get("completed_archived") or [])
    completed_at_map = input_state.get("completed_at") if isinstance(input_state.get("completed_at"), dict) else {}
    completed_items_map = input_state.get("completed_items") if isinstance(input_state.get("completed_items"), dict) else {}
    tracking_map = input_state.get("tracking", {}) if isinstance(input_state.get("tracking"), dict) else {}
    visible_items = []
    for item in items:
        override = state["overrides"].get(str(item.get("id")), {})
        if override:
            item["platform_title"] = item.get("title")
            item["platform_due_ts"] = item.get("due_ts")
            item.update(override)
            item["has_local_override"] = True
        # Normalize the response projection, including old Canvas caches and
        # local date overrides. Never rewrite the upstream cache for display.
        if item.get("due_ts"):
            try:
                due = datetime.fromisoformat(str(item["due_ts"]).replace("Z", "+00:00"))
                if due.tzinfo:
                    due = due.astimezone(timezone(timedelta(hours=8)))
                item["due_str"] = due.strftime("%Y-%m-%d" if due.hour == due.minute == 0 else "%Y-%m-%d %H:%M")
            except (ValueError, TypeError):
                pass
        elif "due_ts" in override:
            item["due_str"] = "—"
        item_id = item.get("id")
        is_completed_or_hidden = item_id in completed or item_id in hidden
        if item_id in completed:
            item["done"] = True
            item["local_completed"] = True
        if is_completed_or_hidden:
            snap_completed_at = (
                completed_items_map.get(str(item_id), {}).get("completed_at")
                if isinstance(completed_items_map.get(str(item_id)), dict)
                else None
            )
            recorded_completed_at = completed_at_map.get(str(item_id)) or snap_completed_at
            if recorded_completed_at:
                item["completed_at"] = recorded_completed_at
        track_entry = tracking_map.get(str(item_id))
        if isinstance(track_entry, dict):
            item["tracking_state"] = track_entry.get("tracking_state", "active")
            item["snooze_until"] = track_entry.get("snooze_until")
            item["last_reviewed_at"] = track_entry.get("last_reviewed_at")
        if item_id in deleted:
            continue
        if is_completed_or_hidden:
            if item_id in archived:
                continue
            if completed_retention_days is not None and completed_retention_days > 0 and now is not None:
                effective_completed_ts = item.get("completed_at") or item.get("due_ts")
                if is_completed_expired(effective_completed_ts, completed_retention_days, now):
                    continue
        visible_items.append(item)
    response["data"] = visible_items
    response["hidden"] = state["hidden"]
    response["highlighted"] = state["highlighted"]
    response["deleted"] = state["deleted"]
    response["completed"] = state["completed"]
    response["overrides"] = state["overrides"]
    if tracking_map:
        response["tracking"] = tracking_map
    return response
