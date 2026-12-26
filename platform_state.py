"""Shared helpers for platform item state and todo responses."""
from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Callable

from storage import locked_json_update, read_json_file, write_json_file

from task_state import (
    SHANGHAI_TZ,
    format_due_display,
    normalize_remote_status,
    parse_due_shanghai,
    resolve_task_state,
)

STATE_KEYS = ("hidden", "highlighted", "deleted", "completed")
DEFAULT_STATE = {"hidden": [], "highlighted": [], "deleted": [], "completed": [], "overrides": {}}
VALID_STATE_ACTIONS = {"hide", "unhide", "highlight", "unhighlight", "delete", "undelete", "complete", "uncomplete"}
VALID_TRACKING_STATES = frozenset({"active", "snoozed", "someday"})
_KNOWN_PLATFORMS = frozenset({"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"})


CST = SHANGHAI_TZ


def _parse_due_datetime(raw: str | None) -> datetime | None:
    info = parse_due_shanghai(raw)
    return info.effective_dt if info is not None else None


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
    if raw.get("reopened"):
        completed_set = set(normalized["completed"])
        reopened = [
            item for item in dict.fromkeys(id_type(item) for item in raw["reopened"])
            if item not in completed_set
        ]
        if reopened:
            normalized["reopened"] = reopened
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
            if old.get("reopened") and "reopened" not in normalized:
                blocked = set(normalized["completed"]) | set(normalized["deleted"])
                kept_reopened = [item for item in old["reopened"] if item not in blocked]
                if kept_reopened:
                    normalized["reopened"] = kept_reopened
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

            was_hidden = item_id in state["hidden"]
            was_completed = item_id in state["completed"]
            was_reopened = item_id in (state.get("reopened") or [])

            def _clear_reopened():
                if state.get("reopened"):
                    state["reopened"] = [x for x in state["reopened"] if x != item_id]
                    if not state["reopened"]:
                        state.pop("reopened", None)

            def _clear_archived():
                if state.get("completed_archived"):
                    state["completed_archived"] = [x for x in state["completed_archived"] if x != item_id]
                    if not state["completed_archived"]:
                        state.pop("completed_archived", None)

            def _clear_completed_at():
                if isinstance(state.get("completed_at"), dict):
                    state["completed_at"].pop(str(item_id), None)
                    if not state["completed_at"]:
                        state.pop("completed_at", None)

            if exclusive:
                if action in {"complete", "uncomplete"}:
                    state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                if action == "hide":
                    state["completed"] = [existing for existing in state["completed"] if existing != item_id]
                    if isinstance(state.get("completed_items"), dict):
                        state["completed_items"].pop(str(item_id), None)
                        if not state["completed_items"]:
                            state.pop("completed_items", None)
                    _clear_reopened()

            if action == "hide":
                if item_id not in state["hidden"]:
                    state["hidden"].append(item_id)
                    changed_meta["action"] = "hide"
                state.setdefault("completed_at", {}).setdefault(str(item_id), datetime.now(CST).isoformat())
                _clear_archived()
            elif action == "unhide" and was_hidden:
                state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                _clear_archived()
                if item_id not in state["completed"]:
                    _clear_completed_at()
                changed_meta["action"] = "unhide"
            elif action == "highlight" and item_id not in state["highlighted"]:
                state["highlighted"].append(item_id)
            elif action == "unhighlight":
                state["highlighted"] = [existing for existing in state["highlighted"] if existing != item_id]
            elif action == "delete" and item_id not in state["deleted"]:
                state["deleted"].append(item_id)
                state["hidden"] = [existing for existing in state["hidden"] if existing != item_id]
                state["highlighted"] = [existing for existing in state["highlighted"] if existing != item_id]
                state["completed"] = [existing for existing in state["completed"] if existing != item_id]
                if isinstance(state.get("completed_items"), dict):
                    state["completed_items"].pop(str(item_id), None)
                    if not state["completed_items"]:
                        state.pop("completed_items", None)
                _clear_reopened()
                _clear_archived()
                _clear_completed_at()
                changed_meta["action"] = "delete"
            elif action == "undelete":
                state["deleted"] = [existing for existing in state["deleted"] if existing != item_id]
            elif action == "complete":
                now_iso = datetime.now(CST).isoformat()
                if item_id not in state["completed"]:
                    state["completed"].append(item_id)
                    changed_meta["action"] = "complete"
                elif exclusive and was_hidden:
                    changed_meta["action"] = "complete"
                _clear_reopened()
                state.setdefault("completed_at", {})[str(item_id)] = now_iso
                _clear_archived()
                if snapshot:
                    snap = state.setdefault("completed_items", {}).setdefault(str(item_id), {
                        field: snapshot[field]
                        for field in ("id", "title", "course", "due_ts", "due_str", "type", "item_type", "url", "remote_status")
                        if field in snapshot
                    })
                    if isinstance(snap, dict):
                        for field in ("item_type", "remote_status"):
                            if field in snapshot and field not in snap:
                                snap[field] = snapshot[field]
                        snap["completed_at"] = now_iso
                elif isinstance((state.get("completed_items") or {}).get(str(item_id)), dict):
                    state["completed_items"][str(item_id)]["completed_at"] = now_iso
            elif action == "uncomplete":
                state["completed"] = [existing for existing in state["completed"] if existing != item_id]
                if isinstance(state.get("completed_items"), dict):
                    state["completed_items"].pop(str(item_id), None)
                    if not state["completed_items"]:
                        state.pop("completed_items", None)
                _clear_archived()
                if item_id not in state["hidden"]:
                    _clear_completed_at()

                remote_submitted = False
                if isinstance(snapshot, dict):
                    remote_submitted = (
                        normalize_remote_status(
                            snapshot.get("remote_status"),
                            raw_done=snapshot.get("done") if "done" in snapshot else None,
                        )
                        == "submitted"
                    )
                newly_reopened = False
                if remote_submitted or (not was_completed and not (exclusive and was_hidden)):
                    reopened_list = state.setdefault("reopened", [])
                    if item_id not in reopened_list:
                        reopened_list.append(item_id)
                        newly_reopened = True

                if was_completed or newly_reopened:
                    changed_meta["action"] = "uncomplete"
                elif exclusive and was_hidden:
                    changed_meta["action"] = "unhide"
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

    def update_override(
        self,
        username: str,
        item_id,
        patch: dict | None = None,
        restore: bool = False,
        *,
        actor: str = "web",
    ) -> dict:
        item_id = self._id_type(item_id)
        allowed = {field: value for field, value in (patch or {}).items() if field in {"title", "due_ts"}}
        path = self._state_path(username)
        source_name = path.name[:-len("_state.json")] if path.name.endswith("_state.json") else None
        change_info = {"changed": False, "override": None}

        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []):
                return state
            key = str(item_id)
            prev = dict(state["overrides"].get(key) or {}) if key in state["overrides"] else None
            if restore:
                if key in state["overrides"]:
                    state["overrides"].pop(key, None)
                    change_info["changed"] = True
                    change_info["override"] = None
            elif allowed:
                updated = {**(prev or {}), **allowed}
                if updated != prev:
                    state["overrides"][key] = updated
                    change_info["changed"] = True
                    change_info["override"] = updated
            return state

        result = locked_json_update(path, DEFAULT_STATE.copy(), apply_update)
        if source_name in _KNOWN_PLATFORMS and change_info["changed"]:
            try:
                import agent_ledger
                emit = getattr(agent_ledger, "record_entity_event", None)
                if emit:
                    canon_id = getattr(agent_ledger, "canonical_entity_id", None)
                    eid = (
                        canon_id("platform_assignment", item_id, source=source_name)
                        if callable(canon_id)
                        else agent_ledger.assignment_id(source_name, item_id)
                    )
                    emit(
                        username,
                        "platform_assignment",
                        "override_restored" if restore else "override_updated",
                        eid,
                        {
                            "source": source_name,
                            "override": change_info["override"],
                            "restore": bool(restore),
                        },
                        actor=actor,
                    )
            except Exception:
                pass
        return result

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


def state_to_retention_map(state: dict | None) -> dict[str, dict]:
    """Convert a PlatformStateStore state dict into the per-item map expected by
    ``platforms.base.merge_platform_items_with_retention()``.
    """
    if not isinstance(state, dict):
        return {}
    hidden = {str(x) for x in (state.get("hidden") or [])}
    deleted = {str(x) for x in (state.get("deleted") or [])}
    expired_deleted = {str(x) for x in (state.get("expired_deleted") or [])}
    completed = {str(x) for x in (state.get("completed") or [])}
    reopened = {str(x) for x in (state.get("reopened") or [])}
    all_ids = hidden | deleted | expired_deleted | completed | reopened
    result: dict[str, dict] = {}
    for item_id in all_ids:
        local_completion = (
            "completed"
            if item_id in completed
            else ("reopened" if item_id in reopened else "none")
        )
        result[item_id] = {
            "ignored": item_id in hidden,
            "deleted": item_id in deleted,
            "expired_deleted": item_id in expired_deleted,
            "local_completion": local_completion,
        }
    return result


def filter_retention_candidates(
    existing_items: list[dict] | None,
    incoming_items: list[dict] | None,
) -> list[dict]:
    """Keep existing items that still exist upstream (preserving first_seen_at)
    or carry a deadline anchor eligible for 30-day overdue retention.
    """
    incoming_ids = {
        str(it["id"])
        for it in (incoming_items or ())
        if isinstance(it, dict) and it.get("id") is not None
    }
    candidates: list[dict] = []
    for it in existing_items or ():
        if not isinstance(it, dict) or it.get("id") is None:
            continue
        if str(it["id"]) in incoming_ids:
            candidates.append(it)
            continue
        if it.get("due_effective_ts") or it.get("due_ts") or it.get("due_date") or it.get("due"):
            candidates.append(it)
    return candidates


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
    reopened_list = list(input_state.get("reopened") or [])
    reopened = set(reopened_list)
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
            formatted_due = format_due_display(str(item["due_ts"]))
            if formatted_due:
                item["due_str"] = formatted_due
        elif "due_ts" in override:
            item["due_str"] = "—"
        item_id = item.get("id")
        is_hidden = item_id in hidden
        local_completion = (
            "completed"
            if item_id in completed
            else ("reopened" if item_id in reopened else "none")
        )
        has_remote_info = ("remote_status" in item) or ("done" in item)
        raw_remote = normalize_remote_status(
            item.get("remote_status"),
            raw_done=item.get("done") if "done" in item else None,
        )
        track_entry = tracking_map.get(str(item_id))
        t_state = track_entry.get("tracking_state", "active") if isinstance(track_entry, dict) else "active"
        t_snooze = track_entry.get("snooze_until") if isinstance(track_entry, dict) else None
        resolved = resolve_task_state(
            is_platform=True,
            remote_status=raw_remote,
            local_completion=local_completion,
            ignored=is_hidden,
            tracking_state=t_state,
            snooze_until=t_snooze,
        )
        is_completed_or_hidden = resolved.is_done or is_hidden
        if resolved.is_done:
            item["done"] = True
            if local_completion == "completed":
                item["local_completed"] = True
        elif local_completion == "reopened" or item.get("done"):
            item["done"] = False
        if local_completion != "none":
            item["local_completion"] = local_completion
        if has_remote_info or local_completion != "none" or resolved.unsubmitted_warning:
            item["remote_status"] = resolved.remote_status
            item["unsubmitted_warning"] = resolved.unsubmitted_warning
        if is_completed_or_hidden:
            snap_completed_at = (
                completed_items_map.get(str(item_id), {}).get("completed_at")
                if isinstance(completed_items_map.get(str(item_id)), dict)
                else None
            )
            recorded_completed_at = completed_at_map.get(str(item_id)) or snap_completed_at
            if recorded_completed_at:
                item["completed_at"] = recorded_completed_at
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
    if reopened_list:
        response["reopened"] = reopened_list
    if tracking_map:
        response["tracking"] = tracking_map
    return response
