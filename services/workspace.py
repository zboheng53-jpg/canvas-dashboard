"""Shared workspace operations and projections used by browser and Agent routes."""
import canvas_auth
import copy
import haoke_client
import inspect
import ketangpai_client
import platform_sync
import project_store
import re
import recurring_todo_store
import schedule_store
import sync_credibility
import tag_store
import tongji_oj_client
import tx_wal
import workspace_agenda
from platform_state import (
    DEFAULT_STATE as PLATFORM_DEFAULT_STATE,
    is_completed_expired,
    normalize_state as normalize_platform_state,
    project_platform_items,
)
from platforms.base import normalize_item_type
from task_state import parse_due_shanghai, personal_task_fields
import zhihuishu_store
import zhixuemeng_client
from action_contract import (
    ActionConflictError,
    ActionValidationError,
    action_fields,
    apply_tracking_fields,
    check_version,
    custom_action_ref as _custom_action_ref,
    fingerprint,
    migrate_plan,
    platform_action_ref,
    replay,
    short_title,
)
from canvas_auth import cached_items as canvas_cached_items, load_state, resolve_item_id as resolve_canvas_item_id, update_state
from datetime import date, datetime, timedelta
from flask import jsonify, request, session
from haoke_client import (
    load_state as load_haoke_state,
    update_state as update_haoke_state,
)
from ketangpai_client import (
    load_state as load_ktp_state,
    update_state as update_ktp_state,
)
from services.academic import get_term_info
from storage import JsonFileCorruptionError, locked_json_update, read_json_file, write_json_file
from tongji_oj_client import (
    load_state as load_tjoj_state,
    update_state as update_tjoj_state,
)
from user_paths import user_dir
from web_common import CST, api_error, invalid_request_response, read_json_request
from zhixuemeng_client import (
    load_state as load_zxm_state,
    update_state as update_zxm_state,
)


def _todos_file(username):
    return user_dir(username) / "custom_todos.json"


def _todo_timestamp():
    return datetime.now(CST).isoformat()


def _next_monotonic_iso(prev_values, now_iso: str) -> str:
    if isinstance(prev_values, str) or prev_values is None:
        raw_prevs = [prev_values] if prev_values else []
    else:
        raw_prevs = [v for v in prev_values if isinstance(v, str) and v.strip()]
    if not raw_prevs:
        return now_iso
    prev_set = set(raw_prevs)
    use_z = now_iso.endswith("Z")
    now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=CST)
    max_prev_dt = None
    for raw in raw_prevs:
        try:
            text = raw.strip()
            if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
                dt = datetime.fromisoformat(f"{text}T00:00:00+08:00")
            else:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=now_dt.tzinfo)
            if max_prev_dt is None or dt > max_prev_dt:
                max_prev_dt = dt
        except (TypeError, ValueError):
            continue
    if (max_prev_dt is None or now_dt > max_prev_dt) and now_iso not in prev_set:
        return now_iso
    candidate_dt = (
        max_prev_dt.astimezone(now_dt.tzinfo) + timedelta(microseconds=1)
        if max_prev_dt is not None and now_dt <= max_prev_dt
        else now_dt + timedelta(microseconds=1)
    )
    candidate = candidate_dt.isoformat()
    if use_z and candidate.endswith("+00:00"):
        candidate = candidate[:-6] + "Z"
    while candidate in prev_set:
        candidate_dt = candidate_dt + timedelta(microseconds=1)
        candidate = candidate_dt.isoformat()
        if use_z and candidate.endswith("+00:00"):
            candidate = candidate[:-6] + "Z"
    return candidate


def _emit_ledger(username, entity_type, action, entity_id, payload=None, actor="web", *, tx_id=None, event_id=None):
    import agent_ledger
    agent_ledger.emit_entity_event(
        username, entity_type, action, entity_id, payload, actor=actor, tx_id=tx_id, event_id=event_id
    )


def _apply_workspace_ledger(ctx: tx_wal.TxContext):
    if not ctx.ledger_events:
        return
    import agent_ledger
    if len(ctx.ledger_events) == 1 and ctx.ledger_events[0].get("kind") == "entity":
        ev = ctx.ledger_events[0]
        kwargs = {"actor": ev.get("actor", "web")}
        try:
            params = inspect.signature(agent_ledger.record_entity_event).parameters
            accepts_tx = "tx_id" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            accepts_tx = True
        if accepts_tx:
            kwargs["tx_id"] = ctx.tx_id
            kwargs["event_id"] = ev.get("event_id")
        agent_ledger.emit_entity_event(
            ctx.username,
            ev["entity_type"],
            ev["action"],
            ev["entity_id"],
            ev.get("payload"),
            **kwargs,
        )
    else:
        agent_ledger.emit_batch(ctx.username, ctx.ledger_events, tx_id=ctx.tx_id)


def _apply_custom_todo_create_primary(ctx: tx_wal.TxContext):
    todo = copy.deepcopy(ctx.payload["todo"])
    req_id = todo.get("request_id")

    def add(current):
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(ctx.username))
        current = _normalize_todos(current)
        if any(isinstance(t, dict) and t.get("id") == todo["id"] for t in current):
            return current
        if req_id and any(isinstance(t, dict) and t.get("request_id") == req_id for t in current):
            return current
        current.append(copy.deepcopy(todo))
        return current

    locked_json_update(_todos_file(ctx.username), [], add)
    return ctx.result


def _is_custom_todo_create_applied(ctx: tx_wal.TxContext) -> bool:
    todo_id = ctx.payload["todo"]["id"]
    current = read_json_file(_todos_file(ctx.username), [])
    return isinstance(current, list) and any(isinstance(t, dict) and t.get("id") == todo_id for t in current)


def _apply_custom_todo_update_primary(ctx: tx_wal.TxContext):
    todo_id = ctx.payload["todo_id"]
    post_todo = copy.deepcopy(ctx.payload["post_todo"])
    expected_ts = (ctx.expected_version or {}).get("expected_updated_at")
    post_ts = ctx.payload["post_updated_at"]

    def update(current):
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(ctx.username))
        current = _normalize_todos(current)
        for idx, todo in enumerate(current):
            if todo.get("id") == todo_id:
                if todo.get("updated_at") == post_ts:
                    return current
                if expected_ts is not None and todo.get("updated_at") != expected_ts:
                    return current
                current[idx] = copy.deepcopy(post_todo)
                break
        return current

    locked_json_update(_todos_file(ctx.username), [], update)
    return ctx.result


def _is_custom_todo_update_applied(ctx: tx_wal.TxContext) -> bool:
    todo_id = ctx.payload["todo_id"]
    post_ts = ctx.payload["post_updated_at"]
    current = read_json_file(_todos_file(ctx.username), [])
    return isinstance(current, list) and any(
        isinstance(t, dict) and t.get("id") == todo_id and t.get("updated_at") == post_ts
        for t in current
    )


def _apply_custom_todo_update_secondary(ctx: tx_wal.TxContext):
    floor = ctx.payload.get("detach_progress_floor")
    if isinstance(floor, dict) and floor.get("track_id") and floor.get("timestamp"):
        project_store.record_track_progress_floor(ctx.username, floor["track_id"], floor["timestamp"])


def _apply_custom_todo_delete_primary(ctx: tx_wal.TxContext):
    todo_id = ctx.payload["todo_id"]

    def remove(current):
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(ctx.username))
        return [t for t in current if not (isinstance(t, dict) and t.get("id") == todo_id)]

    locked_json_update(_todos_file(ctx.username), [], remove)
    return ctx.result


def _is_custom_todo_delete_applied(ctx: tx_wal.TxContext) -> bool:
    todo_id = ctx.payload["todo_id"]
    current = read_json_file(_todos_file(ctx.username), [])
    return isinstance(current, list) and all(
        not (isinstance(t, dict) and t.get("id") == todo_id) for t in current
    )


def _apply_custom_todo_delete_secondary(ctx: tx_wal.TxContext):
    floor = ctx.payload.get("progress_floor")
    if isinstance(floor, dict) and floor.get("track_id") and floor.get("timestamp"):
        project_store.record_track_progress_floor(ctx.username, floor["track_id"], floor["timestamp"])


def _apply_purge_expired_primary(ctx: tx_wal.TxContext):
    delete_ids = set(ctx.payload.get("delete_ids") or ())

    def remove_expired(current):
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(ctx.username))
        return [
            t
            for t in _normalize_todos(current)
            if not (t.get("id") in delete_ids and t.get("done") and t.get("track_id") is None)
        ]

    remaining = locked_json_update(_todos_file(ctx.username), [], remove_expired)
    return _normalize_todos(remaining)


def _is_purge_expired_applied(ctx: tx_wal.TxContext) -> bool:
    delete_ids = set(ctx.payload.get("delete_ids") or ())
    current = read_json_file(_todos_file(ctx.username), [])
    return isinstance(current, list) and all(
        not (isinstance(t, dict) and t.get("id") in delete_ids) for t in current
    )


def _apply_clear_completed_primary(ctx: tx_wal.TxContext):
    delete_ids = set(ctx.payload.get("delete_custom_ids") or ())
    archive_step_ids = set(ctx.payload.get("archive_track_step_ids") or ())
    if not delete_ids and not archive_step_ids:
        return ctx.result

    def apply_todos(current):
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(ctx.username))
        remaining = []
        for t in _normalize_todos(current):
            tid = t.get("id")
            if tid in delete_ids and t.get("done") and t.get("track_id") is None:
                continue
            if tid in archive_step_ids and t.get("done") and t.get("track_id") is not None:
                t["completed_archived"] = True
            remaining.append(t)
        return remaining

    locked_json_update(_todos_file(ctx.username), [], apply_todos)
    return ctx.result


def _is_clear_completed_primary_applied(ctx: tx_wal.TxContext) -> bool:
    delete_ids = set(ctx.payload.get("delete_custom_ids") or ())
    archive_step_ids = set(ctx.payload.get("archive_track_step_ids") or ())
    if not delete_ids and not archive_step_ids:
        return True
    current = read_json_file(_todos_file(ctx.username), [])
    if not isinstance(current, list):
        return False
    for t in current:
        if not isinstance(t, dict):
            continue
        tid = t.get("id")
        if tid in delete_ids:
            return False
        if tid in archive_step_ids and t.get("done") and not t.get("completed_archived"):
            return False
    return True


def _apply_clear_completed_secondary(ctx: tx_wal.TxContext):
    rec_targets = ctx.payload.get("archive_recurring") or []
    if rec_targets:
        recurring_todo_store.apply_archive_completed_occurrences(ctx.username, rec_targets)

    platform_items = ctx.payload.get("archive_platform_items")
    if isinstance(platform_items, dict):
        for source, raw_entries in platform_items.items():
            if not raw_entries:
                continue
            store, _ = _platform_state_store(ctx.username, source, "0")
            if store is None:
                continue
            planned = []
            for entry in raw_entries:
                if isinstance(entry, dict):
                    planned.append((store._id_type(entry["id"]), bool(entry.get("local"))))
                else:
                    planned.append((store._id_type(entry), False))

            def apply_archive(raw_state, *, _store=store, _planned=planned):
                state = normalize_platform_state(raw_state, _store._id_type)
                existing = list(state.get("completed_archived") or [])
                existing_set = set(existing)
                local_done = set(state.get("completed") or ()) | set(state.get("hidden") or ())
                deleted = set(state.get("deleted") or ()) | set(state.get("expired_deleted") or ())
                reopened = set(state.get("reopened") or ())
                to_add = []
                for item_id, is_local in _planned:
                    if item_id in existing_set or item_id in deleted:
                        continue
                    if is_local:
                        if item_id not in local_done:
                            continue
                    elif item_id in reopened:
                        continue
                    existing_set.add(item_id)
                    to_add.append(item_id)
                if to_add:
                    state["completed_archived"] = [*existing, *to_add]
                return state

            locked_json_update(
                store._state_path(ctx.username),
                copy.deepcopy(PLATFORM_DEFAULT_STATE),
                apply_archive,
            )
    else:
        for source in ctx.payload.get("archive_platforms") or ():
            store, _ = _platform_state_store(ctx.username, source, "0")
            archive_fn = getattr(store, "archive_completed", None)
            if callable(archive_fn):
                archive_fn(ctx.username)


tx_wal.register_handler(
    "custom_todo_create",
    tx_wal.TxHandler(
        apply_primary=_apply_custom_todo_create_primary,
        is_primary_applied=_is_custom_todo_create_applied,
        apply_ledger=_apply_workspace_ledger,
    ),
)
tx_wal.register_handler(
    "custom_todo_update",
    tx_wal.TxHandler(
        apply_primary=_apply_custom_todo_update_primary,
        apply_secondary=_apply_custom_todo_update_secondary,
        is_primary_applied=_is_custom_todo_update_applied,
        apply_ledger=_apply_workspace_ledger,
    ),
)
tx_wal.register_handler(
    "custom_todo_delete",
    tx_wal.TxHandler(
        apply_primary=_apply_custom_todo_delete_primary,
        apply_secondary=_apply_custom_todo_delete_secondary,
        is_primary_applied=_is_custom_todo_delete_applied,
        apply_ledger=_apply_workspace_ledger,
    ),
)
tx_wal.register_handler(
    "custom_todos_purge_expired",
    tx_wal.TxHandler(
        apply_primary=_apply_purge_expired_primary,
        is_primary_applied=_is_purge_expired_applied,
        apply_ledger=_apply_workspace_ledger,
    ),
)
tx_wal.register_handler(
    "clear_completed_todos",
    tx_wal.TxHandler(
        apply_primary=_apply_clear_completed_primary,
        apply_secondary=_apply_clear_completed_secondary,
        is_primary_applied=_is_clear_completed_primary_applied,
        apply_ledger=_apply_workspace_ledger,
    ),
)


def _normalize_todos(todos):
    for todo in todos:
        migrate_plan(todo)
        if "labels" not in todo:
            todo["labels"] = []
        if "subtasks" not in todo:
            todo["subtasks"] = []
        if "tag_id" not in todo:
            todo["tag_id"] = None
        if "track_id" not in todo:
            todo["track_id"] = None
        if "track_order" not in todo:
            todo["track_order"] = None
        if "tracking_state" not in todo:
            todo["tracking_state"] = "active"
        if "snooze_until" not in todo:
            todo["snooze_until"] = None
        if "last_reviewed_at" not in todo:
            todo["last_reviewed_at"] = None
        if "updated_at" not in todo:
            # Legacy completed records have no completion timestamp. Preserve
            # their historic expiry behaviour rather than treating migration
            # time as a fresh completion.
            todo["updated_at"] = todo.get("created_at") or (todo.get("due_date") if todo.get("done") and todo.get("due_date") else _todo_timestamp())
    return todos


def _load_todos(username):
    project_store.ensure_migrated(username, base_dir=user_dir(username))
    return _normalize_todos(read_json_file(_todos_file(username), []))


def _project_todo_fields(username, todo, *, tags_by_id=None, tracks_by_id=None, today_iso=None):
    if tags_by_id is None:
        tags_by_id = tag_store.tag_map(username)
    if tracks_by_id is None:
        tracks_by_id = {t["id"]: t for t in project_store.load_state(username)["projects"]}
    tag_id = todo.get("tag_id")
    tag = tags_by_id.get(tag_id) if isinstance(tag_id, int) else None
    track_id = todo.get("track_id")
    track = tracks_by_id.get(track_id) if isinstance(track_id, int) else None
    track_status = track["status"] if track else None
    return {
        **todo,
        **personal_task_fields(todo, today_iso=today_iso, track_status=track_status or ("paused" if track_id is not None else None)),
        "tag_id": tag["id"] if tag else None,
        "tag_name": tag["name"] if tag else None,
        "tag_color": tag["color"] if tag else None,
        "track_id": track_id,
        "track_name": track["name"] if track else None,
        "track_status": track_status,
        "canonical_ref": _custom_action_ref(todo),
        "last_reviewed_at": todo.get("last_reviewed_at"),
        "completed_archived": bool(todo.get("completed_archived", False)),
    }


def _plain_custom_completed_ts(todo: dict) -> str | None:
    return (
        todo.get("completed_at")
        or todo.get("updated_at")
        or todo.get("due_date")
        or todo.get("created_at")
    )


def _purge_expired_completed_custom_todos(
    username: str, retention_days: int | None, now: datetime | None = None, *, stored_todos=None,
) -> list[dict]:
    todos = _load_todos(username) if stored_todos is None else _normalize_todos([dict(todo) for todo in stored_todos])
    if retention_days is None or retention_days <= 0:
        return todos
    now_ref = now or datetime.now(CST)
    has_expired = any(
        t.get("done")
        and t.get("track_id") is None
        and is_completed_expired(_plain_custom_completed_ts(t), retention_days, now_ref)
        for t in todos
    )
    if not has_expired:
        return todos

    def plan():
        current = _normalize_todos(read_json_file(_todos_file(username), []))
        expired = [
            t
            for t in current
            if t.get("done")
            and t.get("track_id") is None
            and is_completed_expired(_plain_custom_completed_ts(t), retention_days, now_ref)
        ]
        if not expired:
            return tx_wal.TxPlan(payload={}, result=current, skip=True)
        events = [
            {
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": "deleted",
                "entity_id": _custom_action_ref(t),
                "payload": {"id": t["id"]},
                "actor": "system",
            }
            for t in expired
        ]
        return tx_wal.TxPlan(
            payload={"delete_ids": [t["id"] for t in expired]},
            ledger_events=events,
            recovery_info={"primary_file": "custom_todos.json", "secondary_files": [], "ledger_required": True},
            result=[t for t in current if t not in expired],
        )

    return tx_wal.execute_tx(username, "custom_todos_purge_expired", plan_fn=plan)


def build_custom_todos_view(
    username: str,
    *,
    now_cst: datetime,
    today_iso: str,
    retention_days: int,
    tags_by_id: dict,
    tracks_by_id: dict,
    stored_todos: list[dict] | None = None,
    recurring_store: dict | None = None,
) -> dict:
    today = now_cst.date()
    todos = [
        _project_todo_fields(
            username,
            t,
            tags_by_id=tags_by_id,
            tracks_by_id=tracks_by_id,
            today_iso=today_iso,
        )
        for t in _purge_expired_completed_custom_todos(username, retention_days, now=now_cst, stored_todos=stored_todos)
    ]

    for r_item in recurring_todo_store.get_homepage_items(
        username,
        today=today,
        include_completed=True,
        completed_retention_days=retention_days,
        exclude_archived=True,
        store=recurring_store,
    ):
        tag = tags_by_id.get(r_item.get("tag_id")) if isinstance(r_item.get("tag_id"), int) else None
        todos.append({
            "id": r_item["id"],
            "raw_id": r_item["id"],
            "text": r_item["title"],
            "details": r_item.get("details", ""),
            "due_date": r_item["due_date"],
            "done": r_item["done"],
            "skipped": r_item.get("skipped", False),
            "is_recurring": True,
            "series_id": r_item["series_id"],
            "original_due_date": r_item["original_due_date"],
            "interval_weeks": r_item["interval_weeks"],
            "repeat_label": r_item["repeat_label"],
            "labels": [f"↻ {r_item['repeat_label']}"],
            "tag_id": tag["id"] if tag else None,
            "tag_name": tag["name"] if tag else None,
            "tag_color": tag["color"] if tag else None,
            "tracking_state": r_item["tracking_state"],
            "snooze_until": r_item["snooze_until"],
            "last_reviewed_at": r_item.get("last_reviewed_at"),
            "task_status": r_item["task_status"],
            "deadline": r_item["deadline"],
            "is_deferred": r_item["is_deferred"],
            "surfaced_from_snooze": r_item["surfaced_from_snooze"],
            "active": True,
            "source": "custom",
            "created_at": r_item.get("series_created_at"),
            "ref": r_item["action_ref"],
            "canonical_ref": r_item["action_ref"],
        })

    todos.sort(key=lambda t: (
        1 if t["done"] else 0,
        0 if t.get("due_date") else 1,
        t.get("due_date") or "9999-99-99",
    ))
    return {
        "ok": True,
        "data": [{**t, "ref": t.get("ref") or t["canonical_ref"]} for t in todos],
        "today": today_iso,
    }


def _plan_unarchived_completed_platform_items(username: str, source: str, store) -> list[dict]:
    if store is None:
        return []
    state_path = store._state_path(username)
    cache_name = getattr(store, "_cache_filename", None)
    cache_path = state_path.with_name(cache_name) if cache_name else None
    if not state_path.exists() and (cache_path is None or not cache_path.exists()):
        return []
    state = store.load(username)
    cached = read_json_file(cache_path, []) if cache_path is not None else []
    items = cached.get("items", []) if isinstance(cached, dict) else cached
    known = {str(item["id"]) for item in items if isinstance(item, dict) and item.get("id") is not None}
    rows = [*items, *({"id": item_id} for item_id in state["completed"] if str(item_id) not in known)]
    local_done = {str(item_id) for item_id in state.get("completed") or ()} | {
        str(item_id) for item_id in state.get("hidden") or ()
    }
    seen = set()
    targets: list[dict] = []
    for task in project_platform_items(rows, state):
        if task.state.is_done and not task.archived:
            raw_id = task.raw["id"]
            key = str(raw_id)
            if key in seen:
                continue
            seen.add(key)
            targets.append({"id": store._id_type(raw_id), "local": key in local_done})
    return targets


def clear_completed_todos(username: str, *, actor: str = "web") -> dict:
    """Delete plain completed custom todos and archive completed track/recurring/platform items in 1 WAL tx."""

    def plan():
        project_store.ensure_migrated(username, base_dir=user_dir(username))
        current = _normalize_todos(read_json_file(_todos_file(username), []))
        delete_todos = [t for t in current if t.get("done") and t.get("track_id") is None]
        archive_step_ids = [
            t["id"]
            for t in current
            if t.get("done") and t.get("track_id") is not None and not t.get("completed_archived")
        ]
        archive_recurring = recurring_todo_store.plan_archive_completed_occurrences(username)

        archive_platform_items: dict[str, list[dict]] = {}
        archived_platform_count = 0
        for source in ("canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"):
            store, _ = _platform_state_store(username, source, "0")
            if store is not None and callable(getattr(store, "archive_completed", None)):
                entries = _plan_unarchived_completed_platform_items(username, source, store)
                if entries:
                    archive_platform_items[source] = entries
                    archived_platform_count += len(entries)

        deleted_custom_count = len(delete_todos)
        archived_track_count = len(archive_step_ids)
        archived_recurring_count = len(archive_recurring)
        total_cleared = (
            deleted_custom_count
            + archived_track_count
            + archived_recurring_count
            + archived_platform_count
        )
        summary = {
            "deleted_custom_count": deleted_custom_count,
            "archived_track_count": archived_track_count,
            "archived_recurring_count": archived_recurring_count,
            "archived_platform_count": archived_platform_count,
            "total_cleared": total_cleared,
        }
        if total_cleared == 0:
            return tx_wal.TxPlan(payload={}, result=summary, skip=True)

        events = [
            {
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": "deleted",
                "entity_id": _custom_action_ref(t),
                "payload": {"id": t["id"]},
                "actor": actor,
            }
            for t in delete_todos
        ]
        secondary_files = []
        if archive_recurring:
            secondary_files.append("recurring_todos.json")
        secondary_files.extend(f"{src}_state.json" for src in archive_platform_items)
        return tx_wal.TxPlan(
            payload={
                "delete_custom_ids": [t["id"] for t in delete_todos],
                "archive_track_step_ids": archive_step_ids,
                "archive_recurring": archive_recurring,
                "archive_platform_items": archive_platform_items,
            },
            ledger_events=events,
            recovery_info={
                "primary_file": "custom_todos.json",
                "secondary_files": secondary_files,
                "ledger_required": bool(events),
            },
            result=summary,
        )

    return tx_wal.execute_tx(username, "clear_completed_todos", plan_fn=plan)


def _validate_tag_and_track(username, fields, data=None):
    resolved = dict(fields)
    if "tag_id" in resolved:
        if resolved["tag_id"] is not None and tag_store.get_tag(username, resolved["tag_id"]) is None:
            raise ActionValidationError("标签不存在")
    elif data and isinstance(data.get("tag"), str) and data["tag"].strip():
        tag = tag_store.get_or_create_tag(username, data["tag"])
        resolved["tag_id"] = tag["id"]
    if "track_id" in resolved and resolved["track_id"] is not None:
        tracks = {t["id"]: t for t in project_store.load_state(username)["projects"]}
        track = tracks.get(resolved["track_id"])
        if track is None or track["status"] != "active":
            raise ActionValidationError("所属主线不存在或未处于进行中")
    return resolved


def _platform_state_store(username, source, item_id):
    if source == "canvas":
        return getattr(canvas_auth, "_state_store", None), resolve_canvas_item_id(username, item_id)
    if source == "haoke":
        return getattr(haoke_client, "_state_store", None), item_id
    if source == "zhixuemeng":
        return getattr(zhixuemeng_client, "_state_store", None), item_id
    if source == "zhihuishu":
        return getattr(zhihuishu_store, "_state_store", None), item_id
    if source == "ketangpai":
        return getattr(ketangpai_client, "_state_store", None), item_id
    if source == "tongjioj":
        store = getattr(tongji_oj_client, "_state_store", None) or getattr(tongji_oj_client, "_STATE", None)
        return store, item_id
    return None, item_id


def _save_todos(username, todos):
    write_json_file(_todos_file(username), todos)


def _parse_calendar_due(value):
    info = parse_due_shanghai(value)
    return info.effective_dt if info is not None else None


CALENDAR_CATEGORIES = {
    "all": {
        "id": "all",
        "name": "Canvas Dashboard · 综合",
        "color": "#4F46E5",
        "description": "全部课程、作业待办、项目计划与日常排程",
    },
    "courses": {
        "id": "courses",
        "name": "Canvas Dashboard · 课表",
        "color": "#2563EB",
        "description": "仅包含学期课表节次与教室地点",
    },
    "assignments": {
        "id": "assignments",
        "name": "Canvas Dashboard · 作业",
        "color": "#DC2626",
        "description": "Canvas、好课、智学盟、智慧树、课堂派、同济 OJ 作业与个人待办",
    },
    "projects": {
        "id": "projects",
        "name": "Canvas Dashboard · 计划",
        "color": "#EA580C",
        "description": "长期项目任务与行动推进计划",
    },
    "schedule": {
        "id": "schedule",
        "name": "Canvas Dashboard · 日程",
        "color": "#059669",
        "description": "单次与周期日常排程事项",
    },
}


CATEGORY_ALIASES = {
    "all": "all",
    "course": "courses",
    "courses": "courses",
    "assignment": "assignments",
    "assignments": "assignments",
    "todo": "assignments",
    "todos": "assignments",
    "project": "projects",
    "projects": "projects",
    "plan": "projects",
    "plans": "projects",
    "schedule": "schedule",
    "schedules": "schedule",
}


def _calendar_sync_warning(plat_eval: dict | None, task_raw: dict) -> str | None:
    warnings: list[str] = []
    if bool(task_raw.get("retained_after_upstream_drop")) or int(task_raw.get("missing_streak") or 0) > 0:
        warnings.append("该作业上次同步未在远端出现，当前为防误删保留记录")
    if isinstance(plat_eval, dict):
        unconfirmed_scopes = plat_eval.get("unconfirmed_scopes") or []
        course_id = str(task_raw.get("course_id") or "").strip()
        course_name = str(task_raw.get("course") or "").strip()
        in_unconfirmed_scope = False
        if unconfirmed_scopes and (course_id or course_name):
            for scope in unconfirmed_scopes:
                sid = str(scope.get("id") or "").strip()
                sname = str(scope.get("name") or "").strip()
                if (course_id and sid == course_id) or (course_name and (sname == course_name or sid == course_name)):
                    in_unconfirmed_scope = True
                    break
        if in_unconfirmed_scope:
            warnings.append("所属课程本次同步尚未确认，显示的是上次缓存数据")
        elif (
            plat_eval.get("connection_state") != "unconfigured"
            and not plat_eval.get("is_confirmed")
            and plat_eval.get("ui_summary")
        ):
            warnings.append(str(plat_eval["ui_summary"]))
    if not warnings:
        return None
    return "；".join(dict.fromkeys(warnings))


def _calendar_items_with_credibility(username, category=None):
    now = datetime.now(CST)
    items = []
    cat_key = CATEGORY_ALIASES.get((category or "all").strip().lower(), "all")
    cal_report = None

    if cat_key in ("all", "assignments"):
        for todo in _load_todos(username):
            if todo.get("done") or todo.get("track_id") is not None:
                continue
            if todo.get("due_date"):
                items.append({
                    "source": "Custom",
                    "id": todo.get("id"),
                    "title": todo.get("text"),
                    "due_date": todo.get("due_date"),
                })
            for index, subtask in enumerate(todo.get("subtasks") or [], start=1):
                if not isinstance(subtask, dict) or subtask.get("done") or not subtask.get("due_date"):
                    continue
                subtask_id = subtask.get("id")
                if subtask_id is None:
                    subtask_id = index
                items.append({
                    "source": "Custom",
                    "id": f"{todo.get('id')}-subtask-{subtask_id}",
                    "title": subtask.get("text"),
                    "due_date": subtask.get("due_date"),
                    "course": todo.get("text"),
                })

        today_date = now.date()
        for occ in recurring_todo_store.get_range_occurrences(username, today_date - timedelta(days=30), today_date + timedelta(days=90)):
            if occ["status"] == "pending":
                items.append({
                    "source": "Custom",
                    "id": occ["id"],
                    "uid": f"recurring-{occ['series_id']}-{occ['original_due_date']}",
                    "title": f"↻ {occ['title']}",
                    "due_date": occ["due_date"],
                    "course": "重复待办",
                })

        cal_report = sync_credibility.calendar_eligibility_report(
            username, now=now, legacy_default=True
        )
        eligible = cal_report["eligible_sources"]
        eval_platforms = cal_report["evaluation"]["platforms"]

        labels = {
            "canvas": "Canvas", "haoke": "Haoke", "zhixuemeng": "Zhixuemeng",
            "zhihuishu": "Zhihuishu", "ketangpai": "Ketangpai", "tongjioj": "TongjiOJ",
        }
        for source, task in _platform_task_records(username, sources=eligible, today_iso=today_date.isoformat()):
            if task.state.status != "pending":
                continue
            deadline = task.deadline
            if deadline.effective_dt is None or deadline.effective_dt < now - timedelta(days=30):
                continue
            entry = {
                "source": labels[source],
                "id": task.raw["id"],
                "title": task.title,
                "due_ts": deadline.raw,
                "due_date_only": deadline.kind == "date_only",
                "course": task.raw.get("course"),
                "url": task.raw.get("url"),
            }
            sync_warning = _calendar_sync_warning(eval_platforms.get(source), task.raw)
            if sync_warning:
                entry["_sync_warning"] = sync_warning
            items.append(entry)

    if cat_key in ("all", "projects"):
        for item in project_store.calendar_items(username):
            items.append({
                "source": "Project",
                "id": item["id"],
                "uid": item["uid"],
                "title": item["calendar_title"],
                "due_date": item["due_date"],
                "course": item["project_name"],
            })

    if cat_key in ("all", "courses"):
        courses_data = schedule_store.load_courses(username)
        sem_start = courses_data.get("semester_start")
        if not sem_start:
            try:
                _, _, sem_start = get_term_info()
            except Exception:
                sem_start = None

        if sem_start and courses_data.get("courses"):
            try:
                sem_start_date = date.fromisoformat(sem_start)
            except ValueError:
                sem_start_date = None

            if sem_start_date:
                for c_idx, course in enumerate(courses_data["courses"]):
                    c_name = course.get("name") or "课程"
                    c_code = course.get("code") or course.get("id") or f"c{c_idx}"
                    c_teacher = course.get("teacher") or ""
                    for s_idx, session in enumerate(course.get("sessions") or []):
                        weekday = session.get("weekday")
                        start_time = session.get("start_time")
                        end_time = session.get("end_time")
                        if not start_time or not end_time:
                            continue
                        s_loc = session.get("location") or course.get("location") or ""
                        weeks = session.get("weeks")
                        date_start = session.get("date_start")
                        date_end = session.get("date_end")

                        if date_start and date_end:
                            try:
                                ds = date.fromisoformat(date_start)
                                de = date.fromisoformat(date_end)
                                curr = ds
                                while curr <= de:
                                    if schedule_store.course_occurs_on(session, curr, sem_start_date):
                                        day_iso = curr.isoformat()
                                        uid = f"course-{c_code}-{s_idx}-{day_iso}@canvas-dashboard"
                                        desc_lines = [f"课程: {c_name}"]
                                        if s_loc:
                                            desc_lines.append(f"地点: {s_loc}")
                                        if c_teacher:
                                            desc_lines.append(f"教师: {c_teacher}")
                                        if c_code:
                                            desc_lines.append(f"代码: {c_code}")
                                        items.append({
                                            "source": "Course",
                                            "uid": uid,
                                            "title": c_name,
                                            "start_dt": f"{day_iso}T{start_time}:00",
                                            "end_dt": f"{day_iso}T{end_time}:00",
                                            "location": s_loc,
                                            "course": c_name,
                                            "description": "\n".join(desc_lines),
                                        })
                                    curr += timedelta(days=1)
                            except ValueError:
                                pass
                            continue

                        if weekday is None:
                            continue
                        target_weeks = weeks if (weeks and isinstance(weeks, list)) else list(range(1, 19))
                        for w in target_weeks:
                            sess_date = sem_start_date + timedelta(weeks=w - 1, days=weekday)
                            if not schedule_store.course_occurs_on(session, sess_date, sem_start_date):
                                continue
                            day_iso = sess_date.isoformat()
                            uid = f"course-{c_code}-{s_idx}-{day_iso}@canvas-dashboard"
                            desc_lines = [f"课程: {c_name}"]
                            if s_loc:
                                desc_lines.append(f"地点: {s_loc}")
                            if c_teacher:
                                desc_lines.append(f"教师: {c_teacher}")
                            if c_code:
                                desc_lines.append(f"代码: {c_code}")
                            desc_lines.append(f"第 {w} 周")
                            items.append({
                                "source": "Course",
                                "uid": uid,
                                "title": c_name,
                                "start_dt": f"{day_iso}T{start_time}:00",
                                "end_dt": f"{day_iso}T{end_time}:00",
                                "location": s_loc,
                                "course": c_name,
                                "description": "\n".join(desc_lines),
                            })

    if cat_key in ("all", "schedule"):
        sched_items = schedule_store.load_items(username)
        for item in sched_items.get("one_off", []):
            i_date = item.get("date")
            s_time = item.get("start_time")
            e_time = item.get("end_time")
            if not i_date or not s_time or not e_time:
                continue
            uid = f"schedule-oneoff-{item.get('id')}@canvas-dashboard"
            items.append({
                "source": "Schedule",
                "uid": uid,
                "title": item.get("title") or "排程事项",
                "start_dt": f"{i_date}T{s_time}:00",
                "end_dt": f"{i_date}T{e_time}:00",
                "location": item.get("location") or "",
                "description": item.get("details") or "",
            })

        for item in sched_items.get("recurring", []):
            if not item.get("enabled", True):
                continue
            weekday = item.get("weekday")
            s_time = item.get("start_time")
            e_time = item.get("end_time")
            if weekday is None or not s_time or not e_time:
                continue
            start_limit = item.get("start_date") or (now - timedelta(days=14)).date().isoformat()
            end_limit = item.get("end_date") or (now + timedelta(days=120)).date().isoformat()
            try:
                curr_d = date.fromisoformat(start_limit)
                end_d = date.fromisoformat(end_limit)
                while curr_d.weekday() != weekday:
                    curr_d += timedelta(days=1)
                while curr_d <= end_d:
                    day_iso = curr_d.isoformat()
                    if schedule_store.recurring_occurs_on(item, curr_d):
                        uid = f"schedule-recurring-{item.get('id')}-{day_iso}@canvas-dashboard"
                        items.append({
                            "source": "Schedule",
                            "uid": uid,
                            "title": item.get("title") or "周期事项",
                            "start_dt": f"{day_iso}T{s_time}:00",
                            "end_dt": f"{day_iso}T{e_time}:00",
                            "location": item.get("location") or "",
                            "description": item.get("details") or "",
                        })
                    curr_d += timedelta(weeks=1)
            except ValueError:
                pass

    return items, cal_report


def _calendar_items(username, category=None):
    items, _ = _calendar_items_with_credibility(username, category=category)
    return items


def _enrich_recurring_series(series, tags_by_id):
    tag = tags_by_id.get(series.get("tag_id")) if isinstance(series.get("tag_id"), int) else None
    return {
        **series,
        "tag_id": tag["id"] if tag else None,
        "tag_name": tag["name"] if tag else None,
        "tag_color": tag["color"] if tag else None,
    }


def _recurring_todos_list_response(username):
    store = recurring_todo_store.load_store(username)
    tags_by_id = tag_store.tag_map(username)
    series_list = [_enrich_recurring_series(s, tags_by_id) for s in store.get("series", []) if not s.get("deleted_at")]
    return jsonify({"ok": True, "series": series_list})


def _recurring_todo_create_response(username):
    payload = read_json_request()
    if not payload:
        return invalid_request_response()
    if "tag_id" not in payload and isinstance(payload.get("tag"), str) and payload["tag"].strip():
        payload = dict(payload, tag_id=tag_store.get_or_create_tag(username, payload["tag"])["id"])
    created = recurring_todo_store.create_series(username, payload)
    return jsonify({"ok": True, "series": _enrich_recurring_series(created, tag_store.tag_map(username))}), 201


def _recurring_todo_detail_response(username, series_id):
    s = recurring_todo_store.get_series(username, series_id)
    if not s:
        return api_error("series_not_found", "未找到指定重复待办系列", 404)
    today = datetime.now(CST).date()
    start_bound = today - timedelta(days=30)
    end_bound = today + timedelta(days=90)
    tags_by_id = tag_store.tag_map(username)
    occurrences = recurring_todo_store.expand_occurrences(s, start_bound, end_bound)
    return jsonify({"ok": True, "series": _enrich_recurring_series(s, tags_by_id), "occurrences": occurrences})


def _recurring_todo_update_response(username, series_id):
    data = read_json_request()
    if not data:
        return invalid_request_response()
    if "tag_id" not in data and isinstance(data.get("tag"), str) and data["tag"].strip():
        data = dict(data, tag_id=tag_store.get_or_create_tag(username, data["tag"])["id"])
    updated = recurring_todo_store.update_series_rule(username, series_id, data, expected_updated_at=data.get("expected_updated_at"))
    return jsonify({"ok": True, "series": _enrich_recurring_series(updated, tag_store.tag_map(username))})


def _recurring_todo_delete_response(username, series_id):
    deleted = recurring_todo_store.delete_series(username, series_id)
    if not deleted:
        return api_error("series_not_found", "未找到指定重复待办系列", 404)
    return jsonify({"ok": True})


def _recurring_todo_stop_response(username, series_id):
    data = read_json_request() or {}
    updated = recurring_todo_store.stop_series(username, series_id, stop_date=data.get("stop_date"))
    return jsonify({"ok": True, "series": updated})


def _recurring_occurrence_complete_response(username, series_id, date_str):
    data = read_json_request()
    if not data or "done" not in data or type(data["done"]) is not bool:
        return invalid_request_response()
    updated = recurring_todo_store.complete_occurrence(username, series_id, date_str, data["done"])
    return jsonify({"ok": True, "result": updated})


def _recurring_occurrence_skip_response(username, series_id, date_str):
    data = read_json_request() or {}
    skip = data.get("skipped", True)
    updated = recurring_todo_store.skip_occurrence(username, series_id, date_str, skip=skip)
    return jsonify({"ok": True, "result": updated})


def _recurring_occurrence_update_response(username, series_id, date_str):
    data = read_json_request()
    if not data:
        return invalid_request_response()
    updated = recurring_todo_store.update_occurrence(username, series_id, date_str, data)
    return jsonify({"ok": True, "result": updated})


def _schedule_item_payload(data, kind, existing=None):
    if data is None:
        return None
    if data.get("action_ref"):
        raise ActionValidationError("日程已独立管理，请直接填写名称")
    title = existing["title"] if existing and data.get("title") == existing.get("title") else short_title(data.get("title"))
    if not all(isinstance(data.get(key, ""), str) for key in ("start_time", "end_time", "location")):
        return None
    start_time = (data.get("start_time") or "").strip()
    end_time = (data.get("end_time") or "").strip()
    if not title or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", start_time) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", end_time) or start_time >= end_time:
        return None
    payload = {
        "title": title,
        "start_time": start_time,
        "end_time": end_time,
        "location": (data.get("location") or "").strip(),
    }
    if kind == "recurring":
        weekday = data.get("weekday")
        if type(weekday) is not int or not 0 <= weekday <= 6:
            return None
        payload.update({"weekday": weekday, "enabled": bool(data.get("enabled", True))})
        for field in ("start_date", "end_date"):
            value = data.get(field) or ""
            if not isinstance(value, str):
                return None
            if value:
                try:
                    payload[field] = date.fromisoformat(value).isoformat()
                except ValueError:
                    return None
            elif field in data:
                payload[field] = None
        if payload.get("end_date") and payload.get("start_date") and payload["end_date"] < payload["start_date"]:
            return None
        if "skipped_dates" in data:
            if not isinstance(data["skipped_dates"], list):
                return None
            try:
                payload["skipped_dates"] = sorted({date.fromisoformat(value).isoformat() for value in data["skipped_dates"]})
            except (ValueError, TypeError):
                return None
    else:
        try:
            payload["date"] = date.fromisoformat(data.get("date") or "").isoformat()
        except (ValueError, TypeError):
            return None
    for field, value in action_fields(data).items():
        if field in {"details", "request_id", "expected_updated_at"}:
            payload[field] = value
    return payload


def _schedule_update_payload(username, kind, item_id, data):
    if data is None:
        return None
    existing = next((item for item in schedule_store.load_items(username).get(kind, []) if item["id"] == item_id), None)
    return _schedule_item_payload({**(existing or {}), **data}, kind, existing=existing)


def schedule_conflicts(username, kind, payload, ignore_id=None):
    _, _, semester_start = get_term_info()
    return schedule_store.schedule_conflicts(username, kind, payload, ignore_id, semester_start=semester_start)


def _schedule_overlap(username, kind, payload, ignore_id=None):
    return bool(schedule_conflicts(username, kind, payload, ignore_id))


def _project_payload(data, partial=False):
    if data is None:
        return None
    payload = {}
    if not partial or "name" in data:
        name = (data.get("name") or "").strip()
        if not name or len(name) > 100:
            return None
        payload["name"] = name
    if "objective" in data:
        objective = (data.get("objective") or "").strip()
        if len(objective) > 240:
            return None
        payload["objective"] = objective
    if "due_date" in data:
        raw = (data.get("due_date") or "").strip()
        try:
            payload["due_date"] = date.fromisoformat(raw).isoformat() if raw else None
        except ValueError:
            return None
    if "due_highlighted" in data:
        if not isinstance(data["due_highlighted"], bool):
            return None
        payload["due_highlighted"] = data["due_highlighted"]
    payload.update(action_fields(data))
    return payload


def _project_task_payload(data, partial=False):
    if data is None:
        return None
    payload = {}
    if not partial or "name" in data:
        payload["name"] = short_title(data.get("name"))
    if "group_id" in data:
        group_id = data.get("group_id")
        if group_id is not None and (not isinstance(group_id, int) or isinstance(group_id, bool) or group_id < 1):
            return None
        payload["group_id"] = group_id
    for field in ("done", "highlighted"):
        if field in data:
            if not isinstance(data[field], bool):
                return None
            payload[field] = data[field]
    payload.update(action_fields(data))
    return payload


def _next_todo_id(username: str, current: list[dict]) -> int:
    return project_store._next_todo_id(username, current, base_dir=user_dir(username))


def _next_track_order(todos, track_id, *, exclude_id=None):
    orders = (
        todo["track_order"] or 0 for todo in todos
        if todo.get("track_id") == track_id and todo.get("track_order") is not None
        and todo.get("id") != exclude_id
    )
    return max(orders, default=-1) + 1


def create_custom_record(
    username,
    payload,
    *,
    legacy_agent_payload=None,
    actor=None,
    ledger_entity_id_fn=None,
    ledger_payload_fn=None,
):
    def plan():
        project_store.ensure_migrated(username, base_dir=user_dir(username))
        current = read_json_file(_todos_file(username), [])
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(username))
        current = _normalize_todos(current)
        try:
            existing = replay(current, payload)
        except ActionConflictError:
            if legacy_agent_payload is None:
                raise
            # Older Agent writes omitted the tag and track from the request fingerprint.
            existing = replay(current, legacy_agent_payload)
            if existing is None or any(existing.get(key) != payload.get(key) for key in ("tag_id", "track_id")):
                raise
        if existing:
            return tx_wal.TxPlan(payload={}, result=(copy.deepcopy(existing), False), skip=True)

        now = _todo_timestamp()
        # Pre-reserve ID under account_operation BEFORE locking custom_todos.json (zero nested file locks).
        todo_id = _next_todo_id(username, current)
        clean_fields = {
            k: v
            for k, v in payload.items()
            if k not in ("review", "tracking_state", "snooze_until")
        }
        todo = {
            "id": todo_id,
            "done": False,
            "created_at": now,
            "updated_at": now,
            "due_date": None,
            "details": "",
            "highlighted": False,
            "subtasks": [],
            "tag_id": None,
            "track_id": None,
            "track_order": None,
            **clean_fields,
            "request_fingerprint": fingerprint(payload),
        }
        apply_tracking_fields(todo, payload, now)
        track_id = todo["track_id"]
        if track_id is not None:
            todo["track_order"] = _next_track_order(current, track_id)
            todo["uid"] = f"project-task-{track_id}-{todo_id}@canvas-dashboard"
            todo["legacy_ref"] = f"project:{track_id}:{todo_id}"
        todo = migrate_plan(todo)
        ledger_events = []
        if actor is not None:
            eid = ledger_entity_id_fn(todo) if callable(ledger_entity_id_fn) else f"custom:{todo['id']}"
            epayload = ledger_payload_fn(todo) if callable(ledger_payload_fn) else copy.deepcopy(todo)
            ledger_events.append({
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": "created",
                "entity_id": eid,
                "payload": epayload,
                "actor": actor,
            })
        return tx_wal.TxPlan(
            payload={"todo": todo},
            ledger_events=ledger_events,
            expected_version={
                "entity_file": "custom_todos.json",
                "entity_key": str(todo_id),
                "expected_updated_at": None,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "custom_todos.json", "secondary_files": [], "ledger_required": bool(ledger_events)},
            result=(copy.deepcopy(todo), True),
        )

    return tx_wal.execute_tx(username, "custom_todo_create", plan_fn=plan)


def _create_custom_action(username, data, *, actor="web"):
    if data and "request_id" not in data:
        header_key = request.headers.get("Idempotency-Key") if request else None
        if header_key and header_key.strip():
            data = dict(data, request_id=header_key.strip())
    fields = _validate_tag_and_track(username, action_fields(data), data=data)
    payload = {"text": short_title(data.get("text")), **fields}
    payload["labels"] = data.get("labels", []) if isinstance(data.get("labels", []), list) else []
    created, _ = create_custom_record(username, payload, actor=actor)
    enriched = _project_todo_fields(username, created)
    enriched["ref"] = _custom_action_ref(created)
    return enriched


def update_custom_record(
    username,
    identifier,
    fields,
    *,
    legacy_subtasks_version=None,
    agent=False,
    actor=None,
    ledger_action=None,
    ledger_entity_id_fn=None,
    ledger_payload_fn=None,
):
    """Update a personal record by legacy numeric ID or canonical action ref inside a WAL transaction."""

    def plan():
        project_store.ensure_migrated(username, base_dir=user_dir(username))
        current = read_json_file(_todos_file(username), [])
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(username))
        current = _normalize_todos(current)
        target = None
        for todo in current:
            key = todo["id"] if isinstance(identifier, int) else _custom_action_ref(todo)
            if key == identifier:
                target = todo
                break
        if target is None:
            return tx_wal.TxPlan(payload={}, result=(None, False), skip=True)

        check_version(target, fields)
        if legacy_subtasks_version and legacy_subtasks_version != target.get("updated_at"):
            return tx_wal.TxPlan(payload={}, result=(copy.deepcopy(target), True), skip=True)

        expected_ts = target.get("updated_at")
        was_done = bool(target.get("done"))
        old_track_id = target.get("track_id")
        old_completed_ts = target.get("completed_at") or target.get("updated_at") or target.get("created_at") or target.get("due_date")

        post_todo = copy.deepcopy(target)
        now = _next_monotonic_iso(expected_ts, _todo_timestamp())
        if "done" in fields:
            done = fields["done"]
            if type(done) is not bool:
                raise ValueError("done must be bool")
            post_todo["done"] = done
            post_todo["completed_at"] = now if done else None
            post_todo.pop("completed_archived", None)
        old_text = post_todo.get("text", "")
        if "text" in fields and fields["text"] != old_text and len(old_text) > 40 and not agent:
            post_todo.setdefault("original_name", old_text)
        if "track_id" in fields:
            track_id = fields["track_id"]
            if track_id is None and (agent or post_todo.get("track_id") is not None):
                post_todo["track_id"] = None
                post_todo["track_order"] = None
            elif track_id is not None and track_id != post_todo.get("track_id"):
                post_todo["track_order"] = _next_track_order(current, track_id, exclude_id=post_todo["id"] if agent else None)
                uid = f"project-task-{track_id}-{post_todo['id']}@canvas-dashboard"
                if agent:
                    post_todo.setdefault("uid", uid)
                    post_todo.setdefault("legacy_ref", f"project:{track_id}:{post_todo['id']}")
                elif not post_todo.get("uid"):
                    post_todo["uid"] = uid
                post_todo["track_id"] = track_id
        for field, value in fields.items():
            if field not in ("expected_updated_at", "request_id", "review", "tracking_state", "snooze_until", "track_id", "done"):
                post_todo[field] = value
        if agent:
            if "tracking_state" in fields:
                post_todo["tracking_state"] = fields["tracking_state"]
            elif fields.get("snooze_until") is not None:
                post_todo["tracking_state"] = "snoozed"
            if "snooze_until" in fields:
                post_todo["snooze_until"] = fields["snooze_until"]
            if post_todo.get("tracking_state") in ("active", "someday"):
                post_todo["snooze_until"] = None
            if fields.get("review"):
                post_todo["last_reviewed_at"] = now
        else:
            apply_tracking_fields(post_todo, fields, now)
        migrate_plan(post_todo)
        post_todo["updated_at"] = now

        # Completing or undoing a track step NEVER writes projects.json!
        # Only when detaching/moving an already-completed step off its old track do we preserve
        # the old track's historical progress floor.
        detach_floor = None
        if (
            old_track_id is not None
            and post_todo.get("track_id") != old_track_id
            and was_done
            and post_todo.get("done")
            and old_completed_ts
        ):
            detach_floor = {"track_id": old_track_id, "timestamp": old_completed_ts}

        ledger_events = []
        if actor is not None:
            action_name = ledger_action or (
                "completed" if "done" in fields and post_todo.get("done")
                else ("reopened" if "done" in fields else "updated")
            )
            eid = ledger_entity_id_fn(post_todo) if callable(ledger_entity_id_fn) else f"custom:{post_todo['id']}"
            epayload = ledger_payload_fn(post_todo) if callable(ledger_payload_fn) else copy.deepcopy(post_todo)
            if target.get("due_date") != post_todo.get("due_date"):
                epayload["deadline_changed"] = True
            ledger_events.append({
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": action_name,
                "entity_id": eid,
                "payload": epayload,
                "actor": actor,
            })

        return tx_wal.TxPlan(
            payload={
                "todo_id": post_todo["id"],
                "post_todo": post_todo,
                "post_updated_at": now,
                "detach_progress_floor": detach_floor,
            },
            ledger_events=ledger_events,
            expected_version={
                "entity_file": "custom_todos.json",
                "entity_key": str(post_todo["id"]),
                "expected_updated_at": expected_ts,
                "post_updated_at": now,
            },
            recovery_info={
                "primary_file": "custom_todos.json",
                "secondary_files": ["projects.json"] if detach_floor else [],
                "ledger_required": bool(ledger_events),
            },
            result=(copy.deepcopy(post_todo), False),
        )

    return tx_wal.execute_tx(username, "custom_todo_update", plan_fn=plan)


def delete_custom_record(username, identifier, *, actor="web", ledger_payload_fn=None):
    """Delete a personal record by numeric ID or canonical action ref inside a WAL transaction."""

    def plan():
        project_store.ensure_migrated(username, base_dir=user_dir(username))
        current = read_json_file(_todos_file(username), [])
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(username))
        current = _normalize_todos(current)
        target = None
        for todo in current:
            key = todo["id"] if isinstance(identifier, int) else _custom_action_ref(todo)
            if key == identifier:
                target = todo
                break
        if target is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)

        progress_floor = None
        if target.get("track_id") is not None and target.get("done"):
            floor_ts = target.get("completed_at") or target.get("updated_at") or target.get("created_at") or target.get("due_date")
            if floor_ts:
                progress_floor = {"track_id": target["track_id"], "timestamp": floor_ts}

        canon_ref = _custom_action_ref(target)
        epayload = ledger_payload_fn(target) if callable(ledger_payload_fn) else {"id": target["id"]}
        return tx_wal.TxPlan(
            payload={
                "todo_id": target["id"],
                "progress_floor": progress_floor,
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": "deleted",
                "entity_id": canon_ref,
                "payload": epayload,
                "actor": actor,
            }],
            expected_version={
                "entity_file": "custom_todos.json",
                "entity_key": str(target["id"]),
                "expected_updated_at": target.get("updated_at"),
                "post_updated_at": None,
            },
            recovery_info={
                "primary_file": "custom_todos.json",
                "secondary_files": ["projects.json"] if progress_floor else [],
                "ledger_required": True,
            },
            result=copy.deepcopy(target),
        )

    return tx_wal.execute_tx(username, "custom_todo_delete", plan_fn=plan)


def _workspace_actions(username, range_bounds=None):
    actions = []
    tags_by_id = tag_store.tag_map(username)
    tracks = project_store.load_state(username)["projects"]
    tracks_by_id = {t["id"]: t for t in tracks}
    today_iso = datetime.now(CST).date().isoformat()

    for todo in _load_todos(username):
        enriched = _project_todo_fields(
            username, todo, tags_by_id=tags_by_id, tracks_by_id=tracks_by_id, today_iso=today_iso
        )
        custom_ref = enriched["canonical_ref"]
        if todo.get("track_id") is not None:
            track_id = todo["track_id"]
            track = tracks_by_id.get(track_id)
            active = bool(track and track["status"] == "active")
            track_name = track["name"] if track else ""
            legacy_ref = todo.get("legacy_ref")
            ref = legacy_ref or custom_ref
            task_id = todo["id"]
            if isinstance(legacy_ref, str) and legacy_ref.startswith(f"project:{track_id}:"):
                try:
                    task_id = int(legacy_ref.split(":")[2])
                except (ValueError, IndexError):
                    pass
            actions.append({
                **enriched,
                "ref": ref,
                "alt_ref": custom_ref,
                "project_id": track_id,
                "track_id": track_id,
                "project_name": track_name,
                "track_name": track_name,
                "task_id": task_id,
                "title": todo.get("text", ""),
                "source": "project",
                "active": active,
                "editable": active,
                "flagged": bool(todo.get("highlighted")),
                "details": todo.get("details", ""),
            })
            parent_ref = ref
        else:
            active = True
            actions.append({
                **enriched,
                "ref": custom_ref,
                "title": todo.get("text", ""),
                "source": "custom",
                "active": True,
                "editable": True,
                "flagged": bool(todo.get("highlighted")),
                "details": todo.get("details", ""),
            })
            parent_ref = custom_ref

        for index, subtask in enumerate(todo.get("subtasks") or [], 1):
            if isinstance(subtask, dict):
                actions.append({
                    **subtask,
                    "ref": f"{parent_ref}:subtask:{subtask.get('id', index)}",
                    "canonical_ref": f"{custom_ref}:subtask:{subtask.get('id', index)}",
                    "parent_ref": parent_ref,
                    "title": subtask.get("text", ""),
                    "course": todo.get("text", ""),
                    "source": "custom_subtask",
                    "active": active and not todo.get("done"),
                    "done": bool(todo.get("done") or subtask.get("done")),
                    "editable": False,
                })

    if range_bounds:
        start_d, end_d = range_bounds
        r_items = recurring_todo_store.get_range_occurrences(username, start_d, end_d)
    else:
        r_items = recurring_todo_store.get_homepage_items(username, include_completed=True)
    for r_item in r_items:
        tag = tags_by_id.get(r_item.get("tag_id")) if isinstance(r_item.get("tag_id"), int) else None
        actions.append({
            **r_item,
            "ref": r_item["action_ref"],
            "title": r_item["title"],
            "source": "recurring",
            "course": f"重复待办 · {r_item.get('repeat_label', '')}",
            "active": r_item.get("active", True),
            "editable": True,
            "details": r_item.get("details", ""),
            "tag_id": tag["id"] if tag else None,
            "tag_name": tag["name"] if tag else None,
            "tag_color": tag["color"] if tag else None,
        })

    for track in tracks:
        active = track["status"] == "active"
        if track.get("due_date"):
            actions.append({
                "project_id": track["id"],
                "track_id": track["id"],
                "project_name": track["name"],
                "track_name": track["name"],
                "active": active,
                "ref": f"project_due:{track['id']}",
                "canonical_ref": f"project_due:{track['id']}",
                "source": "project_due",
                "title": f"完成项目：{track['name']}",
                "details": track.get("objective", ""),
                "due_date": track["due_date"],
                "done": not active,
                "editable": False,
            })

    actions.extend(_workspace_platform_actions(username, today_iso=today_iso))
    return actions


def _workspace_platform_actions(username, *, sources=None, today_iso=None):
    for todo in platform_todos(username, sources=sources, today_iso=today_iso):
        deadline = todo["deadline"]
        yield {
            **todo,
            "ref": f"{todo['source']}:{todo['id']}",
            "due_date": deadline["day"] if deadline else None,
            "deadline_time": (datetime.fromisoformat(deadline["effective_at"]).strftime("%H:%M")
                              if deadline and not deadline["date_only"] else None),
            "details": todo.get("original_title") or todo["title"],
            "editable": False,
            "active": True,
        }


def resolve_platform_task_ref(username, ref):
    source, _, raw_id = ref.partition(":")
    if source == "canvas":
        canvas_cached_items(username)
        canonical = resolve_canvas_item_id(username, ref)
        if canonical == ref:
            canonical = resolve_canvas_item_id(username, raw_id)
        return platform_action_ref(source, canonical)
    return platform_action_ref(source, raw_id)


def _get_workspace_action(username, ref):
    source = ref.split(":", 1)[0] if ref else None
    if source in platform_sync.PLATFORMS:
        ref = resolve_platform_task_ref(username, ref)
    if ref and ref.startswith("recurring:"):
        occ = recurring_todo_store.get_occurrence_by_ref(username, ref)
        if occ is None:
            return None
        tag = tag_store.get_tag(username, occ.get("tag_id")) if isinstance(occ.get("tag_id"), int) else None
        occ["tag_id"] = tag["id"] if tag else None
        occ["tag_name"] = tag["name"] if tag else None
        occ["tag_color"] = tag["color"] if tag else None
        return occ
    actions = _workspace_platform_actions(username, sources=(source,)) if source in platform_sync.PLATFORMS else _workspace_actions(username)
    matching = [
        action for action in actions
        if ref in (action["ref"], action.get("legacy_ref"), action.get("canonical_ref"))
        and not action.get("deleted_at")
    ]
    if len(matching) > 1:
        raise ActionConflictError("旧事项编号有冲突，请刷新后从最新列表操作")
    if not matching:
        return None
    action = matching[0]
    return {**action, "ref": ref} if action.get("canonical_ref") == ref else action


def _workspace_agenda(username, start, end, *, timed_only=False):
    _, _, semester_start = get_term_info()
    actions = [] if timed_only else _workspace_actions(username, range_bounds=(start, end))
    return workspace_agenda.build(username, start, end, semester_start, actions)


def _project_focus_data(username):
    today = datetime.now(CST).date()
    return workspace_agenda.focus(_workspace_actions(username), today)


def _workspace_day(username, day):
    return _legacy_schedule_today(_workspace_agenda(username, day, day))


def _legacy_schedule_today(agenda):
    day = agenda["days"][0]
    timed, deadlines = list(day["timed"]), []
    # Keep the old timed-deadline shape for existing clients; the range API has
    # a separate deadline band, with exact deadline_time where available.
    for item in day["deadlines"]:
        if item.get("deadline_time") and item["deadline_time"] != "00:00":
            timed.append({**item, "start_time": item["deadline_time"], "end_time": item["deadline_time"]})
        else:
            deadlines.append(item)
    timed.sort(key=lambda item: (item["start_time"], item["title"]))
    return {**day, "timed": timed, "deadlines": deadlines, "term": agenda["term"], "updated_at": agenda["updated_at"]}


def _workspace_agenda_response(username):
    try:
        start = date.fromisoformat(request.args.get("start") or datetime.now(CST).date().isoformat())
        end = date.fromisoformat(request.args.get("end") or (start + timedelta(days=6)).isoformat())
        if not 0 <= (end - start).days <= 62:
            raise ValueError()
    except (TypeError, ValueError):
        raise ActionValidationError("日期范围请使用 YYYY-MM-DD，最多查询 63 天") from None
    timed_only = request.args.get("view") == "timed"
    result = {"ok": True, **_workspace_agenda(username, start, end, timed_only=timed_only)}
    if not timed_only:
        result["sync_status"] = platform_sync.load(username)["platforms"]
    return jsonify(result)


def _workspace_actions_response(username):
    query = request.args.get("q", "").strip().casefold()
    actions = [a for a in _workspace_actions(username) if not a.get("deleted_at")]
    if request.args.get("status", "pending") != "all":
        actions = [a for a in actions if not a["done"] and a.get("active", True) and not a.get("skipped")]
    if query:
        actions = [a for a in actions if query in " ".join(str(a.get(k) or "") for k in ("title", "details", "project_name")).casefold()]
    return jsonify({"ok": True, "actions": actions})


def _workspace_action_response(username, ref):
    action = _get_workspace_action(username, ref)
    if action is None:
        return api_error("action_not_found", "事项不存在或已移除", 404)
    if request.method == "PUT":
        data = read_json_request()
        if data is None:
            return invalid_request_response()
        if not action.get("active", True):
            raise ActionValidationError("请先重新开启所属项目")
        if action["source"] in {"project", "custom"}:
            fields = _validate_tag_and_track(username, action_fields(data), data=data)
            if "title" in data:
                fields["text"] = short_title(data["title"])
            elif "name" in data:
                fields["text"] = short_title(data["name"])
            if "done" in data:
                if type(data["done"]) is not bool:
                    return invalid_request_response()
                fields["done"] = data["done"]
            if "labels" in data:
                if not isinstance(data["labels"], list):
                    return invalid_request_response()
                fields["labels"] = data["labels"]
            if not fields:
                return invalid_request_response()

            custom_ref = action.get("alt_ref") or action["ref"]
            update_custom_record(username, custom_ref, fields, actor="web")
        elif action["source"] in {"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"} and (
            {"done", "tracking_state", "snooze_until", "review"} & set(data)
        ):
            has_done = "done" in data
            has_tracking = bool({"tracking_state", "snooze_until", "review"} & set(data))
            if has_done and type(data["done"]) is not bool:
                return invalid_request_response()
            preview = None
            fields = {}
            if has_tracking:
                fields = action_fields(data)
                now = _todo_timestamp()
                preview = apply_tracking_fields(
                    {
                        "tracking_state": action.get("tracking_state") or "active",
                        "snooze_until": action.get("snooze_until"),
                    },
                    fields,
                    now,
                )
            store, resolved_id = _platform_state_store(username, action["source"], action["id"])
            coalesced = False
            if has_done and has_tracking and store is not None and callable(getattr(store, "update_and_track", None)):
                sig = inspect.signature(store.update_and_track)
                params = sig.parameters
                if "completed" in params and "tracking_state" in params:
                    kw = {
                        "completed": data["done"],
                        "tracking_state": preview["tracking_state"] if ("tracking_state" in fields or "snooze_until" in fields) else None,
                        "reviewed": bool(fields.get("review")),
                        "actor": "web",
                    }
                    if "tracking_state" in fields or "snooze_until" in fields:
                        kw["snooze_until"] = preview["snooze_until"]
                    if "username" in params:
                        store.update_and_track(username, resolved_id, **kw)
                    else:
                        store.update_and_track(resolved_id, **kw)
                    coalesced = True
            if not coalesced:
                if has_done:
                    target_state = "complete" if data["done"] else "uncomplete"
                    if action["source"] == "canvas":
                        update_state(username, target_state, action["id"])
                    elif action["source"] == "haoke":
                        update_haoke_state(username, target_state, action["id"])
                    elif action["source"] == "zhixuemeng":
                        update_zxm_state(username, target_state, action["id"])
                    elif action["source"] == "zhihuishu":
                        zhihuishu_store.update_state(username, target_state, action["id"])
                    elif action["source"] == "ketangpai":
                        update_ktp_state(username, target_state, action["id"])
                    elif action["source"] == "tongjioj":
                        update_tjoj_state(username, target_state, action["id"])
                if has_tracking:
                    set_tracking = getattr(store, "set_tracking", None)
                    if callable(set_tracking):
                        set_tracking(
                            username,
                            resolved_id,
                            tracking_state=preview["tracking_state"] if ("tracking_state" in fields or "snooze_until" in fields) else None,
                            snooze_until=preview["snooze_until"] if ("tracking_state" in fields or "snooze_until" in fields) else None,
                            review=bool(fields.get("review")),
                            actor="web",
                        )
        elif action["source"] == "recurring":
            changes = _validate_tag_and_track(username, action_fields(data), data=data)
            series_id = action["series_id"]
            orig_due_date = action["original_due_date"]
            if "title" in data:
                changes["title"] = short_title(data["title"])
            done_arg = recurring_todo_store._UNSET
            skipped_arg = recurring_todo_store._UNSET
            if "done" in data:
                if type(data["done"]) is not bool:
                    return invalid_request_response()
                done_arg = data["done"]
            if "skipped" in data:
                if type(data["skipped"]) is not bool:
                    return invalid_request_response()
                skipped_arg = data["skipped"]
            occ_changes = {
                k: v
                for k, v in changes.items()
                if k in ("title", "details", "due_date", "tag_id", "tracking_state", "snooze_until", "review")
            }
            if done_arg is not recurring_todo_store._UNSET or skipped_arg is not recurring_todo_store._UNSET or occ_changes:
                recurring_todo_store.mutate_occurrence(
                    username,
                    series_id,
                    orig_due_date,
                    done=done_arg,
                    skipped=skipped_arg,
                    changes=occ_changes or None,
                    actor="web",
                )
        else:
            raise ActionValidationError("此事项请从原始入口编辑")
        action = _get_workspace_action(username, ref)
    return jsonify({"ok": True, "action": action, "schedules": []})


def _project_todo_items(
    username,
    *,
    include_completed=False,
    completed_retention_days: int | None = None,
    exclude_archived: bool = False,
):
    today = datetime.now(CST).date()
    return project_store.todo_items(
        username,
        today=today,
        include_completed=include_completed,
        completed_retention_days=completed_retention_days,
        exclude_archived=exclude_archived,
    )


def _platform_task_records(username, *, sources=None, today_iso=None):
    state_loaders = {
        "canvas": load_state,
        "haoke": load_haoke_state,
        "zhixuemeng": load_zxm_state,
        "zhihuishu": zhihuishu_store.load_state,
        "ketangpai": load_ktp_state,
        "tongjioj": load_tjoj_state,
    }
    directory = user_dir(username)
    for source, load_state_for_source in state_loaders.items():
        if sources is not None and source not in sources:
            continue
        cache_path = directory / f"{source}_cache.json"
        if not cache_path.exists():
            continue
        cached = canvas_cached_items(username) if source == "canvas" else read_json_file(cache_path, [])
        rows = cached.get("items", []) if isinstance(cached, dict) else cached
        for task in project_platform_items(rows, load_state_for_source(username), today_iso=today_iso):
            yield source, task


def _resolve_platform_item_type(item):
    if item.get("item_type"):
        return normalize_item_type(item["item_type"])
    for key in ("type", "type_raw"):
        if item.get(key):
            normalized = normalize_item_type(item[key])
            if normalized != "other":
                return normalized
    return "assignment"


def platform_todos(username, *, sources=None, today_iso=None, include_ignored=False):
    rows = []
    for source, task in _platform_task_records(username, sources=sources, today_iso=today_iso):
        state, item = task.state, task.raw
        if state.is_ignored and not include_ignored:
            continue
        rows.append({
            **state.as_todo_fields(),
            "canonical_ref": platform_action_ref(source, item["id"]),
            "id": str(item["id"]),
            "title": task.title,
            "original_title": item.get("title", ""),
            "description": item.get("description") or item.get("content") or "",
            "note": task.note,
            "course": item.get("course"),
            "due_date": task.override.get("due_ts", item.get("due_ts") or task.deadline.raw),
            "deadline": task.deadline.as_deadline(),
            "source": source,
            "item_type": _resolve_platform_item_type(item),
            "ignored": state.is_ignored,
            "remote_status": state.remote_status,
            "retained_after_upstream_drop": bool(item.get("retained_after_upstream_drop")),
            "local_completion": state.local_completion,
            "unsubmitted_warning": state.unsubmitted_warning,
            "labels": [],
            "last_reviewed_at": (task.tracking or {}).get("last_reviewed_at"),
            "url": item.get("url"),
        })
    return rows


def _manage_project_record(username, project_id, operation, task_id=None):
    data = read_json_request() or {}
    changes = action_fields(data)
    project = project_store.manage_record(username, project_id, operation, changes, task_id)
    if project is None:
        return api_error("project_record_not_found", "项目或任务不存在", 404)
    return jsonify({"ok": True, "project": project})


def _project_trash(username):
    return jsonify({"ok": True, "projects": [], "tasks": []})


def _project_focus(username):
    return jsonify({"ok": True, **_project_focus_data(username)})

