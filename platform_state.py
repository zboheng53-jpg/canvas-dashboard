"""Shared helpers for platform item state and todo responses."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Callable

from storage import locked_json_update, read_json_file, write_json_file

STATE_KEYS = ("hidden", "highlighted", "deleted", "completed")
DEFAULT_STATE = {"hidden": [], "highlighted": [], "deleted": [], "completed": [], "overrides": {}}
VALID_STATE_ACTIONS = {"hide", "unhide", "highlight", "unhighlight", "delete", "undelete", "complete", "uncomplete"}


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
    if raw.get("expired_deleted"):
        normalized["expired_deleted"] = [id_type(item) for item in raw["expired_deleted"]]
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
            if old.get("completed_items"):
                completed_ids = {str(item_id) for item_id in normalized["completed"]}
                normalized["completed_items"] = {key: value for key, value in old["completed_items"].items() if key in completed_ids}
            return normalized
        return locked_json_update(self._state_path(username), DEFAULT_STATE.copy(), apply)

    def update(self, username: str, action: str, item_id, *, note=None, exclusive=False) -> dict:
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
            if action == "hide" and item_id not in state["hidden"]:
                state["hidden"].append(item_id)
                changed_meta["action"] = "hide"
            elif action == "unhide" and item_id in state["hidden"]:
                state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                changed_meta["action"] = "unhide"
            elif action == "highlight" and item_id not in state["highlighted"]:
                state["highlighted"].append(item_id)
            elif action == "unhighlight":
                state["highlighted"] = [existing for existing in state["highlighted"] if existing != item_id]
            elif action == "delete" and item_id not in state["deleted"]:
                state["deleted"].append(item_id)
                state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                state["highlighted"] = [existing for existing in state["highlighted"] if existing != item_id]
                changed_meta["action"] = "delete"
            elif action == "undelete":
                state["deleted"] = [existing for existing in state["deleted"] if existing != item_id]
            elif action == "complete":
                if item_id not in state["completed"]:
                    state["completed"].append(item_id)
                    changed_meta["action"] = "complete"
                if snapshot:
                    state.setdefault("completed_items", {}).setdefault(str(item_id), {
                        field: snapshot[field] for field in ("id", "title", "course", "due_ts", "due_str", "type", "url")
                        if field in snapshot
                    })
            elif action == "uncomplete" and item_id in state["completed"]:
                state["completed"] = [existing for existing in state["completed"] if existing != item_id]
                state.get("completed_items", {}).pop(str(item_id), None)
                changed_meta["action"] = "uncomplete"
            return state

        result = locked_json_update(self._state_path(username), DEFAULT_STATE.copy(), apply_update)
        if source_name in {"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"} and (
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
        if item.get("id") in completed:
            item["done"] = True
            item["local_completed"] = True
    response["data"] = [item for item in items if item.get("id") not in deleted]
    response["hidden"] = state["hidden"]
    response["highlighted"] = state["highlighted"]
    response["deleted"] = state["deleted"]
    response["completed"] = state["completed"]
    response["overrides"] = state["overrides"]
    return response
