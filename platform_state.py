"""Shared helpers for platform item state and todo responses."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Callable

import tx_wal
from action_contract import platform_action_ref
from storage import JsonFileCorruptionError, locked_json_update, read_json_file, write_json_file

from task_state import (
    SHANGHAI_TZ,
    ResolvedTaskState,
    normalize_remote_status,
    resolve_task_state,
)
from time_semantics import DueSpec, parse_due, parse_platform_due, today_shanghai_iso

STATE_KEYS = ("hidden", "highlighted", "deleted", "completed")
DEFAULT_STATE = {"hidden": [], "highlighted": [], "deleted": [], "completed": [], "overrides": {}}
VALID_STATE_ACTIONS = {"hide", "unhide", "highlight", "unhighlight", "delete", "undelete", "complete", "uncomplete"}
VALID_TRACKING_STATES = frozenset({"active", "snoozed", "someday"})
_KNOWN_PLATFORMS = frozenset({"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"})
_UNSET = object()
_LIST_STATE_FIELDS = ("hidden", "highlighted", "deleted", "completed", "reopened", "completed_archived")
_DICT_STATE_FIELDS = ("overrides", "notes", "tracking", "completed_at", "completed_items")


CST = SHANGHAI_TZ


def is_completed_expired(raw_ts: str | None, retention_days: int | None, now: datetime | None = None) -> bool:
    """Return True when a completion/fallback timestamp is older than retention_days."""
    if retention_days is None or retention_days <= 0 or not raw_ts:
        return False
    spec = parse_due(raw_ts)
    dt = spec.original_dt or spec.effective_dt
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

    def _load_cache_snapshot(self, path: Path, source_name: str | None, item_id):
        cache_name = self._cache_filename or (f"{source_name}_cache.json" if source_name else None)
        if not cache_name:
            return None
        cached = read_json_file(path.with_name(cache_name), [])
        rows = cached.get("items", []) if isinstance(cached, dict) else cached
        if isinstance(rows, list):
            return next((item for item in rows if isinstance(item, dict) and str(item.get("id")) == str(item_id)), None)
        return None

    def _compute_status_mutation(
        self,
        state: dict,
        item_id,
        action: str | None,
        *,
        note=None,
        exclusive: bool = False,
        snapshot: dict | None = None,
        now_iso: str,
        clear_archived: bool = True,
    ) -> dict:
        """Mutate `state` in place for a single item's status/note and return changed_meta."""
        changed_meta = {"action": None, "note": None, "item": snapshot}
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

        def _clear_reopened():
            if state.get("reopened"):
                state["reopened"] = [x for x in state["reopened"] if x != item_id]
                if not state["reopened"]:
                    state.pop("reopened", None)

        def _clear_archived():
            if not clear_archived:
                return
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
            state.setdefault("completed_at", {}).setdefault(str(item_id), now_iso)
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
        return changed_meta

    def _compute_tracking_mutation(
        self,
        state: dict,
        item_id,
        *,
        tracking_state: str | None = None,
        clean_snooze: str | None = None,
        review: bool = False,
        now_iso: str,
    ) -> dict:
        key = str(item_id)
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
        new_reviewed = now_iso if review else prev.get("last_reviewed_at")
        entry = {
            "tracking_state": new_state,
            "snooze_until": new_snooze,
            "last_reviewed_at": new_reviewed,
        }
        changed = entry != prev
        if new_state == "active" and new_snooze is None and new_reviewed is None:
            tracking.pop(key, None)
        else:
            tracking[key] = entry
        if tracking:
            state["tracking"] = tracking
        else:
            state.pop("tracking", None)
        return {"changed": changed, "entry": entry}

    def _build_item_target(self, state: dict, item_id, *, fields: tuple[str, ...]) -> dict:
        key = str(item_id)
        target: dict = {}
        for field in fields:
            if field in _LIST_STATE_FIELDS:
                target[field] = item_id in (state.get(field) or [])
            elif field in _DICT_STATE_FIELDS:
                mapping = state.get(field)
                val = mapping.get(key) if isinstance(mapping, dict) else None
                target[field] = dict(val) if isinstance(val, dict) else val
        return target

    def _id_type_name(self) -> str:
        return "int" if self._id_type is int else "str"

    def update(self, username: str, action: str, item_id, *, note=None, exclusive=False, actor: str = "web") -> dict:
        item_id = self._id_type(item_id)
        path = self._state_path(username)
        source_name = path.name[:-len("_state.json")] if path.name.endswith("_state.json") else None

        def plan():
            raw_state = read_json_file(path, DEFAULT_STATE.copy())
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []):
                return tx_wal.TxPlan(payload={}, skip=True, result=state)

            snapshot = None
            if action in {"complete", "uncomplete", "hide", "unhide", "delete"} or note is not None:
                snapshot = self._load_cache_snapshot(path, source_name, item_id)

            now_iso = datetime.now(CST).isoformat()
            changed_meta = self._compute_status_mutation(
                state,
                item_id,
                action,
                note=note,
                exclusive=exclusive,
                snapshot=snapshot,
                now_iso=now_iso,
            )
            fields = (*_LIST_STATE_FIELDS, "notes", "completed_at", "completed_items")
            target = self._build_item_target(state, item_id, fields=fields)
            ledger_events = []
            if source_name in _KNOWN_PLATFORMS and (
                changed_meta["action"] or changed_meta["note"] is not None
            ):
                ledger_events.append({
                    "kind": "local_state",
                    "source": source_name,
                    "raw_id": item_id,
                    "action": changed_meta["action"],
                    "note": changed_meta["note"],
                    "item_meta": changed_meta["item"],
                    "actor": actor,
                })
            return tx_wal.TxPlan(
                payload={
                    "state_filename": path.name,
                    "id_type": self._id_type_name(),
                    "item_id": item_id,
                    "target": target,
                },
                ledger_events=ledger_events,
                result=state,
            )

        return tx_wal.execute_tx(
            username,
            "platform_state_mutation",
            plan_fn=plan,
            base_dir=path.parent,
        )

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
        if tracking_state is not None and tracking_state not in VALID_TRACKING_STATES:
            raise ValueError("无效的跟踪状态，仅支持 active、snoozed 或 someday")
        clean_snooze = _validate_snooze_until(snooze_until)
        if tracking_state == "snoozed" and not clean_snooze:
            raise ValueError("暂缓状态必须提供 snooze_until（YYYY-MM-DD）")

        path = self._state_path(username)
        source_name = path.name[:-len("_state.json")] if path.name.endswith("_state.json") else None

        def plan():
            raw_state = read_json_file(path, DEFAULT_STATE.copy())
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []):
                return tx_wal.TxPlan(payload={}, skip=True, result=state)
            now_iso = datetime.now(CST).isoformat()
            change_info = self._compute_tracking_mutation(
                state,
                item_id,
                tracking_state=tracking_state,
                clean_snooze=clean_snooze,
                review=review,
                now_iso=now_iso,
            )
            target = self._build_item_target(state, item_id, fields=("tracking",))
            ledger_events = []
            if source_name in _KNOWN_PLATFORMS and change_info["changed"] and change_info["entry"]:
                ledger_events.append({
                    "kind": "entity",
                    "entity_type": "platform_assignment",
                    "action": "tracking_updated",
                    "entity_id": platform_action_ref(source_name, item_id),
                    "payload": {"source": source_name, **change_info["entry"]},
                    "actor": actor,
                })
            return tx_wal.TxPlan(
                payload={
                    "state_filename": path.name,
                    "id_type": self._id_type_name(),
                    "item_id": item_id,
                    "target": target,
                },
                ledger_events=ledger_events,
                result=state,
            )

        return tx_wal.execute_tx(
            username,
            "platform_state_mutation",
            plan_fn=plan,
            base_dir=path.parent,
        )

    def update_and_track(
        self,
        username: str,
        item_id,
        *,
        completed: bool | None = None,
        hidden: bool | None = None,
        deleted: bool | None = None,
        note: str | None = None,
        snapshot: dict | None = None,
        tracking_state: str | None = None,
        snooze_until=_UNSET,
        reviewed: bool = False,
        review: bool = False,
        actor: str = "web",
        clear_archived: bool = True,
        exclusive: bool = False,
    ) -> dict:
        """Coalesced status + tracking mutation in 1 state write and 1 batch ledger write inside 1 WAL tx."""
        item_id = self._id_type(item_id)
        do_review = bool(reviewed or review)
        has_tracking = tracking_state is not None or snooze_until is not _UNSET or do_review
        if tracking_state is not None and tracking_state not in VALID_TRACKING_STATES:
            raise ValueError("无效的跟踪状态，仅支持 active、snoozed 或 someday")
        clean_snooze = None if snooze_until is _UNSET else _validate_snooze_until(snooze_until)
        if tracking_state == "snoozed" and not clean_snooze:
            raise ValueError("暂缓状态必须提供 snooze_until（YYYY-MM-DD）")

        undelete_first = deleted is False
        action = None
        effective_exclusive = exclusive
        if deleted is True:
            action = "delete"
        elif hidden is True:
            action = "hide"
            if completed is False:
                effective_exclusive = True
        elif completed is True:
            action = "complete"
            if hidden is False:
                effective_exclusive = True
        elif completed is False:
            action = "uncomplete"
            if hidden is False:
                effective_exclusive = True
        elif hidden is False:
            action = "unhide"
        elif undelete_first:
            action = "undelete"

        has_status = action is not None or note is not None
        path = self._state_path(username)
        source_name = path.name[:-len("_state.json")] if path.name.endswith("_state.json") else None

        def plan():
            raw_state = read_json_file(path, DEFAULT_STATE.copy())
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []) or (not has_status and not has_tracking):
                return tx_wal.TxPlan(payload={}, skip=True, result=state)

            now_iso = datetime.now(CST).isoformat()
            ledger_events = []
            fields: list[str] = []

            if has_status:
                if undelete_first and action != "undelete":
                    state["deleted"] = [existing for existing in state["deleted"] if existing != item_id]
                snap = snapshot
                if snap is None and (action in {"complete", "uncomplete", "hide", "unhide", "delete"} or note is not None):
                    snap = self._load_cache_snapshot(path, source_name, item_id)
                changed_meta = self._compute_status_mutation(
                    state,
                    item_id,
                    action,
                    note=note,
                    exclusive=effective_exclusive,
                    snapshot=snap,
                    now_iso=now_iso,
                    clear_archived=clear_archived,
                )
                fields.extend((*_LIST_STATE_FIELDS, "notes", "completed_at", "completed_items"))
                if source_name in _KNOWN_PLATFORMS and (
                    changed_meta["action"] or changed_meta["note"] is not None
                ):
                    ledger_events.append({
                        "kind": "local_state",
                        "source": source_name,
                        "raw_id": item_id,
                        "action": changed_meta["action"],
                        "note": changed_meta["note"],
                        "item_meta": changed_meta["item"],
                        "actor": actor,
                    })

            if has_tracking:
                change_info = self._compute_tracking_mutation(
                    state,
                    item_id,
                    tracking_state=tracking_state,
                    clean_snooze=clean_snooze,
                    review=do_review,
                    now_iso=now_iso,
                )
                fields.append("tracking")
                if source_name in _KNOWN_PLATFORMS and change_info["changed"] and change_info["entry"]:
                    ledger_events.append({
                        "kind": "entity",
                        "entity_type": "platform_assignment",
                        "action": "tracking_updated",
                        "entity_id": platform_action_ref(source_name, item_id),
                        "payload": {"source": source_name, **change_info["entry"]},
                        "actor": actor,
                    })

            target = self._build_item_target(state, item_id, fields=tuple(dict.fromkeys(fields)))
            return tx_wal.TxPlan(
                payload={
                    "state_filename": path.name,
                    "id_type": self._id_type_name(),
                    "item_id": item_id,
                    "target": target,
                },
                ledger_events=ledger_events,
                result=state,
            )

        return tx_wal.execute_tx(
            username,
            "platform_state_mutation",
            plan_fn=plan,
            base_dir=path.parent,
        )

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

        def plan():
            raw_state = read_json_file(path, DEFAULT_STATE.copy())
            state = normalize_state(raw_state, self._id_type)
            if item_id in state.get("expired_deleted", []):
                return tx_wal.TxPlan(payload={}, skip=True, result=state)
            key = str(item_id)
            prev = dict(state["overrides"].get(key) or {}) if key in state["overrides"] else None
            changed = False
            override_val = None
            if restore:
                if key in state["overrides"]:
                    state["overrides"].pop(key, None)
                    changed = True
                    override_val = None
            elif allowed:
                updated = {**(prev or {}), **allowed}
                if updated != prev:
                    state["overrides"][key] = updated
                    changed = True
                    override_val = updated
            if not changed:
                return tx_wal.TxPlan(payload={}, skip=True, result=state)
            target = self._build_item_target(state, item_id, fields=("overrides",))
            ledger_events = []
            if source_name in _KNOWN_PLATFORMS:
                import agent_ledger
                canon_id = getattr(agent_ledger, "canonical_entity_id", None)
                eid = (
                    canon_id("platform_assignment", item_id, source=source_name)
                    if callable(canon_id)
                    else platform_action_ref(source_name, item_id)
                )
                payload = {"source": source_name, "override": override_val, "restore": bool(restore)}
                if (prev or {}).get("due_ts", ...) != (override_val or {}).get("due_ts", ...):
                    payload["deadline_changed"] = True
                ledger_events.append({
                    "kind": "entity",
                    "entity_type": "platform_assignment",
                    "action": "override_restored" if restore else "override_updated",
                    "entity_id": eid,
                    "payload": payload,
                    "actor": actor,
                })
            return tx_wal.TxPlan(
                payload={
                    "state_filename": path.name,
                    "id_type": self._id_type_name(),
                    "item_id": item_id,
                    "target": target,
                },
                ledger_events=ledger_events,
                result=state,
            )

        return tx_wal.execute_tx(
            username,
            "platform_state_mutation",
            plan_fn=plan,
            base_dir=path.parent,
        )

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

    def archive_completed(self, username: str, *, item_ids: list | None = None) -> int:
        """Archive completed items, including submissions confirmed by the platform."""
        path = self._state_path(username)
        cache_path = path.with_name(self._cache_filename) if self._cache_filename else None
        if item_ids is not None:
            normalized_targets = list(dict.fromkeys(self._id_type(i) for i in item_ids))
            if not normalized_targets:
                return 0
            archived_count = {"value": 0}

            def apply_explicit(raw_state):
                state = normalize_state(raw_state, self._id_type)
                existing_archived = list(state.get("completed_archived") or [])
                existing_set = set(existing_archived)
                added = [item for item in normalized_targets if item not in existing_set]
                archived_count["value"] = len(added)
                if added:
                    state["completed_archived"] = [*existing_archived, *added]
                return state

            locked_json_update(path, DEFAULT_STATE.copy(), apply_explicit)
            return archived_count["value"]

        if not path.exists() and (cache_path is None or not cache_path.exists()):
            return 0
        # Read cache outside the state file lock to avoid nested Level-4 file locks.
        cached = read_json_file(cache_path, []) if cache_path is not None else []
        items = cached.get("items", []) if isinstance(cached, dict) else cached
        archived_count = {"value": 0}

        def apply_update(raw_state):
            state = normalize_state(raw_state, self._id_type)
            existing_archived = list(state.get("completed_archived") or [])
            # A local completion can outlive the platform cache and even a legacy
            # snapshot. Keep that completion eligible for explicit archiving.
            known = {str(item["id"]) for item in items}
            rows = [*items, *({"id": item_id} for item_id in state["completed"] if str(item_id) not in known)]
            targets = list(dict.fromkeys(
                self._id_type(task.raw["id"])
                for task in project_platform_items(rows, state)
                if task.state.is_done and not task.archived
            ))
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
        due_dt = parse_platform_due(item, override).effective_dt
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
    overrides = state.get("overrides", {})
    all_ids = hidden | deleted | expired_deleted | completed | reopened | overrides.keys()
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
        if "due_ts" in overrides.get(item_id, {}):
            result[item_id]["due_ts"] = overrides[item_id]["due_ts"]
    return result


def include_completed_items(items, state):
    records = _state_dict(state, "completed_items")
    known = {str(item.get("id")) for item in items if isinstance(item, dict)}
    return [*items, *(records[key] for item_id in state.get("completed", [])
                      if (key := str(item_id)) in records and key not in known)]


def _state_dict(state, key):
    value = state.get(key)
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class PlatformTask:
    raw: dict
    override: dict
    state: ResolvedTaskState
    deadline: DueSpec
    tracking: dict | None
    completed_at: str | None
    archived: bool
    note: str

    @property
    def title(self):
        return self.override.get("title", self.raw.get("title", ""))


def project_platform_items(items, state, *, today_iso=None, include_snapshots=True):
    """Resolve the cached platform facts plus local edits once for every view."""
    def ids(key):
        return {str(item_id) for item_id in (state.get(key) or [])}

    deleted = ids("deleted") | ids("expired_deleted")
    hidden, completed, reopened = ids("hidden"), ids("completed"), ids("reopened")
    archived = ids("completed_archived")
    overrides = _state_dict(state, "overrides")
    tracking = _state_dict(state, "tracking")
    completed_at = _state_dict(state, "completed_at")
    snapshots = _state_dict(state, "completed_items")
    notes = _state_dict(state, "notes")
    today = today_iso or today_shanghai_iso()
    rows = include_completed_items(items, state) if include_snapshots else items
    for item in rows:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        key = str(item["id"])
        if key in deleted:
            continue
        override = _state_dict(overrides, key)
        tracked = _state_dict(tracking, key) or None
        resolved = resolve_task_state(
            is_platform=True,
            remote_status=normalize_remote_status(item.get("remote_status"), raw_done=item.get("done")),
            local_completion="completed" if key in completed else "reopened" if key in reopened else "none",
            ignored=key in hidden,
            tracking_state=(tracked or {}).get("tracking_state"),
            snooze_until=(tracked or {}).get("snooze_until"),
            today_iso=today,
        )
        yield PlatformTask(
            raw=item, override=override, state=resolved,
            deadline=parse_platform_due(item, override), tracking=tracked,
            completed_at=completed_at.get(key) or _state_dict(snapshots, key).get("completed_at"),
            archived=key in archived, note=notes.get(key, ""),
        )


def build_platform_todos_response(
    result: dict,
    state: dict,
    *,
    items_key: str = "data",
    source: str | None = None,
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
    items = [dict(item) for item in include_completed_items(response.get(items_key, []), input_state)
             if isinstance(item, dict)]
    if auto_delete_expired_hidden and now is not None:
        expired_ids = _auto_delete_expired_hidden(items, state, now)
        if expired_ids:
            if expire_hidden is not None:
                expire_hidden(expired_ids)
            elif save_state is not None:
                save_state(state)

    reopened_list = list(input_state.get("reopened") or [])
    tracking_map = input_state.get("tracking", {}) if isinstance(input_state.get("tracking"), dict) else {}
    visible_items = []
    today_iso = today_shanghai_iso(now)
    for task in project_platform_items(items, {**input_state, **state}, today_iso=today_iso, include_snapshots=False):
        item = task.raw
        if source is not None:
            item["canonical_ref"] = platform_action_ref(source, item["id"])
        override, deadline, resolved = task.override, task.deadline, task.state
        if override:
            item["platform_title"] = item.get("title")
            item["platform_due_ts"] = item.get("due_ts")
            item.update(override)
            item["has_local_override"] = True
        # Normalize the response projection, including old Canvas caches and
        # local date overrides. Never rewrite the upstream cache for display.
        if deadline.effective_dt is not None:
            item["due_str"] = deadline.due_display
            item["deadline"] = deadline.as_deadline()
        elif "due_ts" in override:
            item["due_str"] = "—"
            item["deadline"] = None
        local_completion = resolved.local_completion
        has_remote_info = ("remote_status" in item) or ("done" in item)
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
        if (resolved.is_done or resolved.is_ignored) and task.completed_at:
            item["completed_at"] = task.completed_at
        if task.tracking is not None:
            item["tracking_state"] = resolved.tracking_state
            item["snooze_until"] = resolved.snooze_until
            item["last_reviewed_at"] = task.tracking.get("last_reviewed_at")
            item["is_deferred"] = resolved.is_deferred
        if resolved.is_done:
            if task.archived:
                continue
            if completed_retention_days is not None and completed_retention_days > 0 and now is not None:
                effective_completed_ts = item.get("completed_at") or (
                    deadline.effective_dt.isoformat() if deadline.effective_dt is not None else None
                )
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


def _validate_snooze_until(snooze_until) -> str | None:
    if snooze_until is None:
        return None
    raw_snooze = str(snooze_until).strip()
    if not raw_snooze:
        return ""
    try:
        parsed = date.fromisoformat(raw_snooze)
    except ValueError:
        raise ValueError("暂缓日期须使用 YYYY-MM-DD") from None
    if parsed.isoformat() != raw_snooze:
        raise ValueError("暂缓日期须使用 YYYY-MM-DD")
    return raw_snooze


def _wal_apply_platform_state_primary(ctx: tx_wal.TxContext) -> dict:
    payload = ctx.payload
    state_path = ctx.user_dir / payload["state_filename"]
    id_type = int if payload.get("id_type") == "int" else str
    item_id = id_type(payload["item_id"])
    key = str(item_id)
    target = payload["target"]

    def mutate(raw_state):
        if raw_state is not None and not isinstance(raw_state, dict):
            raise JsonFileCorruptionError(state_path)
        state = normalize_state(raw_state, id_type)
        if item_id in state.get("expired_deleted", []):
            return state
        for field in _LIST_STATE_FIELDS:
            if field not in target:
                continue
            want = bool(target[field])
            items = list(state.get(field) or [])
            if want:
                if item_id not in items:
                    items.append(item_id)
                state[field] = items
            else:
                items = [x for x in items if x != item_id]
                if field in STATE_KEYS:
                    state[field] = items
                elif items:
                    state[field] = items
                else:
                    state.pop(field, None)
        for field in _DICT_STATE_FIELDS:
            if field not in target:
                continue
            val = target[field]
            if val is None:
                if isinstance(state.get(field), dict):
                    state[field].pop(key, None)
                    if field != "overrides" and not state[field]:
                        state.pop(field, None)
            else:
                state.setdefault(field, {})[key] = dict(val) if isinstance(val, dict) else val
        return state

    return locked_json_update(state_path, DEFAULT_STATE.copy(), mutate)


def _wal_is_platform_state_applied(ctx: tx_wal.TxContext) -> bool:
    payload = ctx.payload
    state_path = ctx.user_dir / payload["state_filename"]
    if not state_path.exists():
        return False
    id_type = int if payload.get("id_type") == "int" else str
    item_id = id_type(payload["item_id"])
    key = str(item_id)
    target = payload["target"]
    raw_state = read_json_file(state_path, DEFAULT_STATE.copy())
    if not isinstance(raw_state, dict):
        raise JsonFileCorruptionError(state_path)
    state = normalize_state(raw_state, id_type)
    for field in _LIST_STATE_FIELDS:
        if field in target and (item_id in (state.get(field) or [])) != bool(target[field]):
            return False
    for field in _DICT_STATE_FIELDS:
        if field in target:
            mapping = state.get(field)
            actual = mapping.get(key) if isinstance(mapping, dict) else None
            if actual != target[field]:
                return False
    return True


def _wal_apply_platform_state_ledger(ctx: tx_wal.TxContext) -> None:
    events = ctx.ledger_events
    if not events:
        return
    import agent_ledger

    if len(events) == 1:
        ev = events[0]
        if ev.get("kind") == "local_state":
            agent_ledger.emit_local_state(
                ctx.username,
                ev["source"],
                ev["raw_id"],
                action=ev.get("action"),
                note=ev.get("note"),
                item_meta=ev.get("item_meta"),
                actor=ev.get("actor", "web"),
                tx_id=ctx.tx_id,
                event_id=ev.get("event_id"),
            )
            return
        if ev.get("kind") == "entity":
            agent_ledger.emit_entity_event(
                ctx.username,
                ev["entity_type"],
                ev["action"],
                ev["entity_id"],
                ev.get("payload"),
                actor=ev.get("actor", "web"),
                tx_id=ctx.tx_id,
                event_id=ev.get("event_id"),
            )
            return
    agent_ledger.emit_batch(ctx.username, events, tx_id=ctx.tx_id)


tx_wal.register_handler(
    "platform_state_mutation",
    tx_wal.TxHandler(
        apply_primary=_wal_apply_platform_state_primary,
        is_primary_applied=_wal_is_platform_state_applied,
        apply_ledger=_wal_apply_platform_state_ledger,
    ),
)
