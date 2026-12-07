"""Atomic per-user storage for lightweight Long-Term Tracks and v3->v4 migration."""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

from action_contract import (
    ActionValidationError,
    apply_tracking_fields,
    check_version,
    fingerprint,
    is_deferred,
    migrate_plan,
    replay,
)
import auth
from storage import locked_json_update, read_json_file, write_bytes_file
import user_paths

CST = timezone(timedelta(hours=8))
VERSION = 4
TRACK_STATUSES = {"active", "paused", "completed"}
PROJECT_STATUSES = TRACK_STATUSES


def _file(username: str, base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else user_paths.user_dir(username)
    return root / "projects.json"


def _todos_file(username: str, base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else user_paths.user_dir(username)
    return root / "custom_todos.json"


def _todos_meta_file(username: str, base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else user_paths.user_dir(username)
    return root / "custom_todos_meta.json"


def _now() -> str:
    return datetime.now(CST).isoformat()


def _empty_state() -> dict:
    return {
        "version": VERSION,
        "last_viewed_project_id": None,
        "next_project_id": 1,
        "projects": [],
    }


def _int(value, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _next_id(values) -> int:
    return max((_int(value.get("id")) for value in values if isinstance(value, dict)), default=0) + 1


def _next_todo_id(username: str, current: list[dict], base_dir: Path | None = None) -> int:
    meta_path = _todos_meta_file(username, base_dir=base_dir)
    current_max = max(
        (t.get("id", 0) for t in current if isinstance(t, dict) and isinstance(t.get("id"), int) and not isinstance(t.get("id"), bool)),
        default=0,
    )
    selected: dict = {}

    def allocate(meta):
        stored_next = meta.get("next_id", 0) if isinstance(meta, dict) and isinstance(meta.get("next_id"), int) else 0
        selected["id"] = max(current_max + 1, stored_next)
        return {"next_id": selected["id"] + 1}

    locked_json_update(meta_path, {}, allocate)
    return selected["id"]


def _custom_action_ref(todo: dict) -> str:
    token_payload = {"created_at": todo.get("created_at")}
    digest = hashlib.sha256(json.dumps(token_payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
    return f"custom:{todo['id']}:{digest}"


def _emit_ledger(username: str, entity_type: str, action: str, entity_id, payload: dict | None, actor: str = "web") -> None:
    try:
        import agent_ledger

        emit = getattr(agent_ledger, "record_entity_event", None)
        if emit:
            emit(username, entity_type, action, entity_id, payload, actor=actor)
    except Exception:
        pass


def _tag_lookup(username: str) -> dict[int, dict]:
    try:
        import tag_store

        return tag_store.tag_map(username)
    except Exception:
        return {}


def _normalize_track(project: dict, fallback_id: int, fallback_order: int) -> dict:
    now = _now()
    status = project.get("status")
    if status == "archived":
        status = "paused"
    elif status not in TRACK_STATUSES:
        status = "active"

    updated_at = project.get("updated_at") or project.get("created_at") or now
    completed_at = project.get("completed_at") if status == "completed" else None
    if status == "completed" and not completed_at:
        completed_at = updated_at
    paused_at = (project.get("paused_at") or project.get("archived_at")) if status == "paused" else None
    if status == "paused" and not paused_at:
        paused_at = updated_at

    return {
        "id": _int(project.get("id"), fallback_id),
        "name": str(project.get("name") or "未命名主线")[:100],
        "objective": str(project.get("objective") or "")[:240],
        "due_date": project.get("due_date") or None,
        "due_highlighted": bool(project.get("due_highlighted", False)),
        "status": status,
        "sort_order": _int(project.get("sort_order"), fallback_order),
        "created_at": project.get("created_at") or now,
        "updated_at": updated_at,
        "completed_at": completed_at,
        "paused_at": paused_at,
        "last_progress_at": project.get("last_progress_at") or None,
        "last_reviewed_at": project.get("last_reviewed_at") or None,
    }


def _normalize_state(raw) -> dict:
    if isinstance(raw, list):
        raw = {"version": 1, "projects": raw}
    if not isinstance(raw, dict):
        raw = {}
    tracks = []
    used_ids = set()
    for index, raw_project in enumerate(raw.get("projects") or []):
        if not isinstance(raw_project, dict) or raw_project.get("deleted_at"):
            continue
        track = _normalize_track(raw_project, index + 1, index)
        if track["id"] in used_ids:
            track["id"] = max(used_ids, default=0) + 1
        used_ids.add(track["id"])
        tracks.append(track)
    last_viewed = raw.get("last_viewed_project_id")
    if last_viewed not in used_ids:
        last_viewed = None
    return {
        "version": VERSION,
        "last_viewed_project_id": last_viewed,
        "next_project_id": max(_int(raw.get("next_project_id"), 1), _next_id(tracks)),
        "projects": tracks,
    }


def _needs_migration(raw) -> bool:
    if raw is None:
        return False
    if isinstance(raw, list) or not isinstance(raw, dict):
        return True
    if _int(raw.get("version"), 0) < VERSION:
        return True
    for item in raw.get("projects") or []:
        if isinstance(item, dict) and any(key in item for key in ("tasks", "groups", "goals")):
            return True
    return False


def _extract_v3_migration(raw) -> tuple[dict, list[dict]]:
    if isinstance(raw, list):
        raw = {"version": 1, "projects": raw}
    if not isinstance(raw, dict):
        raw = {}
    now = _now()
    tracks = []
    migrated_todos = []
    used_ids = set()

    for index, raw_project in enumerate(raw.get("projects") or []):
        if not isinstance(raw_project, dict) or raw_project.get("deleted_at"):
            continue
        track = _normalize_track(raw_project, index + 1, index)
        if track["id"] in used_ids:
            track["id"] = max(used_ids, default=0) + 1
        pid = track["id"]
        used_ids.add(pid)

        group_names = {}
        for g_idx, raw_group in enumerate(raw_project.get("groups") or []):
            if isinstance(raw_group, dict):
                gid = _int(raw_group.get("id"), g_idx + 1)
                group_names[gid] = str(raw_group.get("name") or "未命名分组")[:80]

        source_tasks = raw_project.get("tasks")
        legacy = not isinstance(source_tasks, list)
        if legacy:
            source_tasks = raw_project.get("goals") or []

        used_task_ids = set()
        progress_times = [track["last_progress_at"]] if track.get("last_progress_at") else []
        for t_idx, raw_task in enumerate(source_tasks):
            if not isinstance(raw_task, dict):
                continue
            task = migrate_plan(dict(raw_task))
            if task.get("deleted_at"):
                continue
            tid = _int(task.get("id"), t_idx + 1)
            if tid in used_task_ids:
                tid = max(used_task_ids, default=0) + 1
            used_task_ids.add(tid)

            text = str((task.get("text") if legacy else task.get("name")) or "未命名任务")
            details = str(task.get("details") or "")
            group_id = task.get("group_id")
            if group_id in group_names:
                prefix = f"[{group_names[group_id]}] "
                if not details.startswith(prefix):
                    details = f"{prefix}{details}" if details else f"[{group_names[group_id]}]"

            done = bool(task.get("done", False))
            created_at = task.get("created_at") or now
            updated_at = task.get("updated_at") or created_at
            completed_at = (task.get("completed_at") or updated_at) if done else None
            if done and completed_at:
                progress_times.append(completed_at)

            entry = {
                "text": text,
                "details": details,
                "subtasks": copy.deepcopy(task.get("subtasks") or []),
                "due_date": task.get("due_date") or None,
                "done": done,
                "highlighted": bool(task.get("highlighted", False)),
                "labels": [],
                "tag_id": None,
                "track_id": pid,
                "track_order": _int(task.get("sort_order"), t_idx),
                "tracking_state": "active",
                "snooze_until": None,
                "last_reviewed_at": None,
                "uid": f"project-task-{pid}-{tid}@canvas-dashboard",
                "legacy_ref": f"project:{pid}:{tid}",
                "created_at": created_at,
                "updated_at": updated_at,
                "completed_at": completed_at,
            }
            if task.get("original_name"):
                entry["original_name"] = task["original_name"]
            if task.get("estimate_minutes") is not None:
                entry["estimate_minutes"] = task["estimate_minutes"]
            if task.get("request_id"):
                entry["request_id"] = task["request_id"]
            if task.get("request_fingerprint"):
                entry["request_fingerprint"] = task["request_fingerprint"]
            migrated_todos.append(entry)

        if progress_times:
            track["last_progress_at"] = max(progress_times)
        tracks.append(track)

    last_viewed = raw.get("last_viewed_project_id")
    if last_viewed not in used_ids:
        last_viewed = None

    v4_state = {
        "version": VERSION,
        "last_viewed_project_id": last_viewed,
        "next_project_id": max(_int(raw.get("next_project_id"), 1), _next_id(tracks)),
        "projects": tracks,
    }
    return v4_state, migrated_todos


def ensure_migrated(username: str, base_dir: Path | None = None) -> None:
    """Idempotently migrate v1-v3 projects.json into v4 tracks + custom_todos.json."""
    path = _file(username, base_dir=base_dir)
    if not path.exists():
        return
    raw = read_json_file(path, None)
    if not _needs_migration(raw):
        return

    lock_root = Path(base_dir).parent.parent if base_dir is not None else user_paths.DATA_DIR
    with auth.account_operation(username, data_dir=lock_root):
        raw_locked = read_json_file(path, None)
        if not _needs_migration(raw_locked):
            return

        bak_path = path.with_name("projects.json.v3.bak")
        if not bak_path.exists() and path.exists():
            write_bytes_file(bak_path, path.read_bytes())

        v4_state, migrated_todos = _extract_v3_migration(raw_locked)
        if migrated_todos:
            todos_path = _todos_file(username, base_dir=base_dir)

            def append_migrated(current):
                if not isinstance(current, list):
                    current = []
                existing_refs = {
                    t.get("legacy_ref")
                    for t in current
                    if isinstance(t, dict) and t.get("legacy_ref")
                }
                for entry in migrated_todos:
                    if entry["legacy_ref"] in existing_refs:
                        continue
                    item = dict(entry)
                    item["id"] = _next_todo_id(username, current, base_dir=base_dir)
                    current.append(item)
                    existing_refs.add(entry["legacy_ref"])
                return current

            locked_json_update(todos_path, [], append_migrated)

        locked_json_update(path, _empty_state(), lambda _existing: v4_state)


def load_state(username: str) -> dict:
    ensure_migrated(username)
    path = _file(username)
    raw = read_json_file(path, _empty_state())
    normalized = _normalize_state(raw)
    if path.exists() and raw != normalized:
        return locked_json_update(path, _empty_state(), _normalize_state)
    return normalized


def _mutate(username: str, mutator):
    ensure_migrated(username)
    result: dict = {}

    def update(raw):
        state = _normalize_state(raw)
        mutator(state, result)
        return _normalize_state(state)

    state = locked_json_update(_file(username), _empty_state(), update)
    return state, result


def _due_state(due_date: str | None, today: date | None = None):
    if not due_date:
        return None, None
    try:
        due_day = date.fromisoformat(due_date)
    except (TypeError, ValueError):
        return None, None
    delta = (due_day - (today or date.today())).days
    if delta < 0:
        return "overdue", abs(delta)
    if delta == 0:
        return "today", 0
    return "upcoming", delta


def _load_track_todos(username: str) -> list[dict]:
    todos = read_json_file(_todos_file(username), [])
    if not isinstance(todos, list):
        return []
    return [t for t in todos if isinstance(t, dict) and t.get("track_id") is not None]


def _step_sort_key(todo: dict) -> tuple:
    order = todo.get("track_order")
    order_val = order if isinstance(order, int) and not isinstance(order, bool) else 10**9
    return (
        1 if todo.get("done") else 0,
        0 if todo.get("highlighted") else 1,
        todo.get("due_date") or "9999-99-99",
        order_val,
        _int(todo.get("id"), 0),
    )


def _step_view(todo: dict, track_name: str = "", tags_by_id: dict[int, dict] | None = None) -> dict:
    tags_by_id = tags_by_id or {}
    tag_id = todo.get("tag_id")
    tag = tags_by_id.get(tag_id) if isinstance(tag_id, int) else None
    t_state = todo.get("tracking_state") or "active"
    snooze_until = todo.get("snooze_until")
    ref = todo.get("legacy_ref") or _custom_action_ref(todo)
    track_order = todo.get("track_order")
    sort_order = track_order if isinstance(track_order, int) and not isinstance(track_order, bool) else 0
    view = {
        "id": todo["id"],
        "name": todo.get("text", ""),
        "text": todo.get("text", ""),
        "title": todo.get("text", ""),
        "details": todo.get("details", ""),
        "subtasks": copy.deepcopy(todo.get("subtasks") or []),
        "due_date": todo.get("due_date"),
        "done": bool(todo.get("done", False)),
        "highlighted": bool(todo.get("highlighted", False)),
        "track_id": todo.get("track_id"),
        "track_name": track_name,
        "track_order": track_order,
        "sort_order": sort_order,
        "uid": todo.get("uid"),
        "legacy_ref": todo.get("legacy_ref"),
        "ref": ref,
        "tag_id": tag["id"] if tag else None,
        "tag_name": tag["name"] if tag else None,
        "tag_color": tag["color"] if tag else None,
        "tracking_state": t_state,
        "snooze_until": snooze_until,
        "last_reviewed_at": todo.get("last_reviewed_at"),
        "is_deferred": is_deferred(t_state, snooze_until),
        "created_at": todo.get("created_at"),
        "updated_at": todo.get("updated_at"),
        "completed_at": todo.get("completed_at"),
        "completed_archived": bool(todo.get("completed_archived", False)),
    }
    if todo.get("original_name"):
        view["original_name"] = todo["original_name"]
    if todo.get("estimate_minutes") is not None:
        view["estimate_minutes"] = todo["estimate_minutes"]
    if todo.get("request_id"):
        view["request_id"] = todo["request_id"]
    return view


def _track_view(track: dict, track_todos: list[dict] | None = None, today: date | None = None, tags_by_id: dict[int, dict] | None = None) -> dict:
    value = copy.deepcopy(track)
    todos = list(track_todos or [])
    todos.sort(key=_step_sort_key)
    steps = [_step_view(t, track["name"], tags_by_id=tags_by_id) for t in todos]
    completed_count = sum(1 for step in steps if step["done"])
    pending_count = sum(1 for step in steps if not step["done"])

    progress_candidates = [value.get("last_progress_at")] if value.get("last_progress_at") else []
    for step in steps:
        if step["done"] and step.get("completed_at"):
            progress_candidates.append(step["completed_at"])
    value["last_progress_at"] = max(progress_candidates) if progress_candidates else None
    value["completed_count"] = completed_count
    value["pending_count"] = pending_count
    value["total_count"] = completed_count + pending_count
    value["due_state"], value["due_days"] = _due_state(value.get("due_date"), today)
    value["tasks"] = steps
    return value


def _ordered_tracks(state: dict) -> list[dict]:
    status_rank = {"active": 0, "paused": 1, "completed": 2}
    return sorted(
        state["projects"],
        key=lambda track: (
            status_rank.get(track["status"], 9),
            track["sort_order"],
            track["id"],
        ),
    )


def _find_track(state: dict, track_id: int) -> dict | None:
    return next((track for track in state["projects"] if track["id"] == track_id), None)


def load_tracks(username: str, include_deleted: bool = False) -> list[dict]:
    del include_deleted
    state = load_state(username)
    all_todos = _load_track_todos(username)
    tags_by_id = _tag_lookup(username)
    by_track: dict[int, list[dict]] = {}
    for todo in all_todos:
        by_track.setdefault(todo["track_id"], []).append(todo)
    return [_track_view(track, by_track.get(track["id"], []), tags_by_id=tags_by_id) for track in _ordered_tracks(state)]


load_projects = load_tracks


def get_track(username: str, track_id: int) -> dict | None:
    state = load_state(username)
    track = _find_track(state, track_id)
    if track is None:
        return None
    todos = [t for t in _load_track_todos(username) if t.get("track_id") == track_id]
    return _track_view(track, todos, tags_by_id=_tag_lookup(username))


def create_track(username: str, payload: dict, *, actor: str = "web") -> dict:
    def mutation(state, result):
        now = _now()
        active_orders = [t["sort_order"] for t in state["projects"] if t["status"] == "active"]
        track = {
            "id": state["next_project_id"],
            "name": payload["name"],
            "objective": payload.get("objective", ""),
            "due_date": payload.get("due_date"),
            "due_highlighted": bool(payload.get("due_highlighted", False)),
            "status": "active",
            "sort_order": max(active_orders, default=-1) + 1,
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
            "paused_at": None,
            "last_progress_at": None,
            "last_reviewed_at": None,
        }
        state["projects"].append(track)
        state["next_project_id"] += 1
        result["track"] = dict(track)

    _, result = _mutate(username, mutation)
    view = _track_view(result["track"], [])
    _emit_ledger(username, "track", "created", view["id"], result["track"], actor=actor)
    return view


create_project = create_track


def update_track(username: str, track_id: int, changes: dict, *, actor: str = "web") -> dict | None:
    def mutation(state, result):
        track = _find_track(state, track_id)
        if track is None:
            return
        check_version(track, changes)
        for field in ("name", "objective", "due_date", "due_highlighted"):
            if field in changes:
                track[field] = changes[field]
        track["updated_at"] = _now()
        result["track"] = dict(track)

    _, result = _mutate(username, mutation)
    if not result.get("track"):
        return None
    _emit_ledger(username, "track", "updated", track_id, result["track"], actor=actor)
    return get_track(username, track_id)


update_project = update_track


def _set_track_status(username: str, track_id: int, status: str, *, actor: str = "web") -> dict | None:
    if status == "archived":
        status = "paused"

    def mutation(state, result):
        track = _find_track(state, track_id)
        if track is None:
            return
        if status == "active" and track["status"] == "active":
            return
        if status != "active" and track["status"] != "active":
            return
        now = _now()
        track["status"] = status
        track["updated_at"] = now
        track["completed_at"] = now if status == "completed" else None
        track["paused_at"] = now if status == "paused" else None
        if status == "active":
            active_orders = [
                item["sort_order"]
                for item in state["projects"]
                if item["status"] == "active" and item["id"] != track_id
            ]
            track["sort_order"] = max(active_orders, default=-1) + 1
        result["track"] = dict(track)

    _, result = _mutate(username, mutation)
    if not result.get("track"):
        return None
    action_name = {"completed": "completed", "paused": "paused", "active": "reopened"}.get(status, "updated")
    _emit_ledger(username, "track", action_name, track_id, result["track"], actor=actor)
    return get_track(username, track_id)


def complete_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    return _set_track_status(username, track_id, "completed", actor=actor)


def pause_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    return _set_track_status(username, track_id, "paused", actor=actor)


def reopen_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    return _set_track_status(username, track_id, "active", actor=actor)


def review_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    def mutation(state, result):
        track = _find_track(state, track_id)
        if track is None:
            return
        now = _now()
        track["last_reviewed_at"] = now
        track["updated_at"] = now
        result["track"] = dict(track)

    _, result = _mutate(username, mutation)
    if not result.get("track"):
        return None
    _emit_ledger(username, "track", "reviewed", track_id, result["track"], actor=actor)
    return get_track(username, track_id)


complete_project = complete_track
archive_project = pause_track
reopen_project = reopen_track


def reorder_tracks(username: str, track_ids: list[int], *, actor: str = "web") -> list[dict] | None:
    def mutation(state, result):
        active = [track for track in state["projects"] if track["status"] == "active"]
        if len(track_ids) != len(set(track_ids)) or {track["id"] for track in active} != set(track_ids):
            return
        by_id = {track["id"]: track for track in active}
        now = _now()
        for order, track_id in enumerate(track_ids):
            by_id[track_id]["sort_order"] = order
            by_id[track_id]["updated_at"] = now
        result["valid"] = True

    _, result = _mutate(username, mutation)
    if not result.get("valid"):
        return None
    _emit_ledger(username, "track", "reordered", "all", {"track_ids": track_ids}, actor=actor)
    return [track for track in load_tracks(username) if track["status"] == "active"]


reorder_projects = reorder_tracks


def set_last_viewed(username: str, project_id: int) -> int | None:
    def mutation(state, result):
        if _find_track(state, project_id) is None:
            return
        state["last_viewed_project_id"] = project_id
        result["found"] = True

    state, result = _mutate(username, mutation)
    return state["last_viewed_project_id"] if result.get("found") else None


def touch_track_progress(username: str, track_id: int | None, timestamp: str | None = None) -> None:
    if not track_id:
        return
    stamp = timestamp or _now()

    def mutation(state, _result):
        track = _find_track(state, track_id)
        if track is None:
            return
        if not track.get("last_progress_at") or stamp > track["last_progress_at"]:
            track["last_progress_at"] = stamp

    _mutate(username, mutation)


def create_task(username: str, project_id: int, payload: dict, *, actor: str = "web") -> dict | None:
    ensure_migrated(username)
    state = load_state(username)
    track = _find_track(state, project_id)
    if track is None or track["status"] != "active":
        return None
    if payload.get("group_id") is not None:
        return None

    created_todo: dict = {}
    replayed = {"value": False}
    clean_payload = migrate_plan(dict(payload))
    fp_source = {
        k: v
        for k, v in payload.items()
        if k not in ("request_id", "expected_updated_at")
    }
    req_fp = fingerprint(fp_source)

    def add_step(current):
        if not isinstance(current, list):
            current = []
        req_id = payload.get("request_id")
        if req_id:
            existing = next((t for t in current if isinstance(t, dict) and t.get("request_id") == req_id), None)
            if existing:
                if existing.get("request_fingerprint") != req_fp:
                    from action_contract import ActionConflictError

                    raise ActionConflictError("此 request_id 已用于不同内容；请读取已保存事项或使用新的请求标识")
                created_todo.update(existing)
                replayed["value"] = True
                return current

        now = _now()
        todo_id = _next_todo_id(username, current)
        existing_orders = [
            _int(t.get("track_order"), 0)
            for t in current
            if isinstance(t, dict) and t.get("track_id") == project_id and t.get("track_order") is not None
        ]
        done = bool(clean_payload.get("done", False))
        todo = {
            "id": todo_id,
            "text": clean_payload["name"],
            "details": clean_payload.get("details", ""),
            "subtasks": copy.deepcopy(clean_payload.get("subtasks") or []),
            "due_date": clean_payload.get("due_date"),
            "done": done,
            "highlighted": bool(clean_payload.get("highlighted", False)),
            "labels": [],
            "tag_id": clean_payload.get("tag_id"),
            "track_id": project_id,
            "track_order": max(existing_orders, default=-1) + 1,
            "tracking_state": clean_payload.get("tracking_state") or "active",
            "snooze_until": clean_payload.get("snooze_until"),
            "last_reviewed_at": None,
            "uid": f"project-task-{project_id}-{todo_id}@canvas-dashboard",
            "legacy_ref": f"project:{project_id}:{todo_id}",
            "request_id": req_id,
            "request_fingerprint": req_fp,
            "created_at": now,
            "updated_at": now,
            "completed_at": now if done else None,
        }
        if clean_payload.get("estimate_minutes") is not None:
            todo["estimate_minutes"] = clean_payload["estimate_minutes"]
        current.append(todo)
        created_todo.update(todo)
        return current

    locked_json_update(_todos_file(username), [], add_step)
    if not replayed["value"]:
        if created_todo.get("done"):
            touch_track_progress(username, project_id, created_todo.get("completed_at"))
        _emit_ledger(username, "custom_todo", "created", created_todo["id"], created_todo, actor=actor)
    return _step_view(created_todo, track["name"], tags_by_id=_tag_lookup(username))


def _match_track_step(todo: dict, project_id: int, task_id: int) -> bool:
    if not isinstance(todo, dict) or todo.get("track_id") != project_id:
        return False
    return todo.get("legacy_ref") == f"project:{project_id}:{task_id}" or todo.get("id") == task_id


def update_task(username: str, project_id: int, task_id: int, changes: dict, *, actor: str = "web") -> dict | None:
    ensure_migrated(username)
    state = load_state(username)
    track = _find_track(state, project_id)
    if track is None or track["status"] != "active":
        return None
    if changes.get("group_id") is not None:
        return None

    updated_todo: dict = {}
    became_done = {"value": False}

    def apply(current):
        if not isinstance(current, list):
            return current
        target = next((t for t in current if _match_track_step(t, project_id, task_id)), None)
        if target is None:
            return current
        check_version(target, changes)
        old_text = target.get("text", "")
        new_text = changes.get("name", changes.get("text"))
        if new_text is not None and new_text != old_text and len(old_text) > 40:
            target.setdefault("original_name", old_text)
        if new_text is not None:
            target["text"] = new_text
        for field in ("due_date", "highlighted", "details", "planned_on", "estimate_minutes", "subtasks", "tag_id"):
            if field in changes:
                target[field] = changes[field]
        now = _now()
        if "done" in changes:
            was_done = bool(target.get("done"))
            target["done"] = bool(changes["done"])
            target["completed_at"] = now if target["done"] else None
            target.pop("completed_archived", None)
            if target["done"] and not was_done:
                became_done["value"] = True
        apply_tracking_fields(target, changes, now)
        migrate_plan(target)
        target["updated_at"] = now
        updated_todo.update(target)
        return current

    locked_json_update(_todos_file(username), [], apply)
    if not updated_todo:
        return None
    if became_done["value"]:
        touch_track_progress(username, project_id, updated_todo.get("completed_at"))
    action_name = "completed" if "done" in changes and updated_todo.get("done") else ("reopened" if "done" in changes else "updated")
    _emit_ledger(username, "custom_todo", action_name, updated_todo["id"], updated_todo, actor=actor)
    return _step_view(updated_todo, track["name"], tags_by_id=_tag_lookup(username))


def delete_task(username: str, project_id: int, task_id: int, changes: dict | None = None, *, actor: str = "web") -> bool:
    ensure_migrated(username)
    state = load_state(username)
    track = _find_track(state, project_id)
    if track is None:
        return False
    changes = changes or {}
    deleted: dict = {"todo": None}

    def apply(current):
        if not isinstance(current, list):
            return current
        remaining = []
        for todo in current:
            if deleted["todo"] is None and _match_track_step(todo, project_id, task_id):
                check_version(todo, changes)
                deleted["todo"] = dict(todo)
            else:
                remaining.append(todo)
        return remaining

    locked_json_update(_todos_file(username), [], apply)
    if deleted["todo"] is None:
        return False
    _emit_ledger(username, "custom_todo", "deleted", deleted["todo"]["id"], {"id": deleted["todo"]["id"]}, actor=actor)
    return True


def manage_record(
    username: str,
    project_id: int,
    operation: str,
    changes: dict | None = None,
    task_id: int | None = None,
    *,
    keep_steps: bool = False,
    actor: str = "web",
):
    changes = changes or {}
    if operation not in {"delete", "restore"}:
        raise ActionValidationError("未知主线操作")
    ensure_migrated(username)

    if task_id is not None:
        if operation == "delete":
            if not delete_task(username, project_id, task_id, changes, actor=actor):
                return None
            return get_track(username, project_id)
        return get_track(username, project_id)

    track_snapshot = get_track(username, project_id)
    if track_snapshot is None:
        return None
    if operation == "restore":
        return track_snapshot

    def mutation(state, result):
        track = _find_track(state, project_id)
        if track is None:
            return
        check_version(track, changes)
        state["projects"] = [p for p in state["projects"] if p["id"] != project_id]
        if state.get("last_viewed_project_id") == project_id:
            state["last_viewed_project_id"] = None
        result["deleted"] = True

    _, result = _mutate(username, mutation)
    if not result.get("deleted"):
        return None

    todos_path = _todos_file(username)
    if todos_path.exists():
        now = _now()

        def cleanup_steps(current):
            if not isinstance(current, list):
                return current
            if keep_steps:
                for todo in current:
                    if isinstance(todo, dict) and todo.get("track_id") == project_id:
                        todo["track_id"] = None
                        todo["track_order"] = None
                        todo["updated_at"] = now
                return current
            return [t for t in current if not (isinstance(t, dict) and t.get("track_id") == project_id)]

        locked_json_update(todos_path, [], cleanup_steps)

    _emit_ledger(username, "track", "deleted", project_id, {"id": project_id, "name": track_snapshot["name"]}, actor=actor)
    return track_snapshot


delete_track = manage_record


def reorder_tasks(username: str, project_id: int, placements: list, *, actor: str = "web") -> list[dict] | None:
    ensure_migrated(username)
    state = load_state(username)
    track = _find_track(state, project_id)
    if track is None or track["status"] != "active":
        return None

    ids = []
    for placement in placements:
        if isinstance(placement, dict):
            if placement.get("group_id") is not None:
                return None
            ids.append(placement.get("id"))
        elif isinstance(placement, int) and not isinstance(placement, bool):
            ids.append(placement)
        else:
            return None

    if len(ids) != len(set(ids)):
        return None

    reordered_todos: list[dict] = []
    valid = {"value": False}

    def apply(current):
        if not isinstance(current, list):
            return current
        track_steps = [t for t in current if isinstance(t, dict) and t.get("track_id") == project_id]
        if len(track_steps) != len(ids):
            return current
        matched = []
        for raw_id in ids:
            step = next((t for t in track_steps if _match_track_step(t, project_id, raw_id)), None)
            if step is None or step["id"] in {m["id"] for m in matched}:
                return current
            matched.append(step)
        now = _now()
        for order, step in enumerate(matched):
            step["track_order"] = order
            step["updated_at"] = now
        reordered_todos.extend(matched)
        valid["value"] = True
        return current

    locked_json_update(_todos_file(username), [], apply)
    if not valid["value"]:
        return None
    _emit_ledger(username, "track", "steps_reordered", project_id, {"track_id": project_id}, actor=actor)
    tags_by_id = _tag_lookup(username)
    return [_step_view(t, track["name"], tags_by_id=tags_by_id) for t in reordered_todos]


def overview(username: str, today: date | None = None) -> dict:
    target = today or datetime.now(CST).date()
    date_text = target.isoformat()
    active = []
    for track in load_tracks(username):
        if track["status"] != "active":
            continue
        pending = [step for step in track["tasks"] if not step["done"]]
        active_pending = [step for step in pending if not step.get("is_deferred")]
        pending_dates = [step["due_date"] for step in pending if step.get("due_date")]
        if track.get("due_date"):
            pending_dates.append(track["due_date"])
        recent_task = pending[0] if pending else None
        entry = {
            "id": track["id"],
            "name": track["name"],
            "objective": track["objective"],
            "due_date": track["due_date"],
            "due_highlighted": track["due_highlighted"],
            "status": track["status"],
            "sort_order": track["sort_order"],
            "created_at": track["created_at"],
            "updated_at": track["updated_at"],
            "last_progress_at": track["last_progress_at"],
            "last_reviewed_at": track["last_reviewed_at"],
            "completed_count": track["completed_count"],
            "pending_count": track["pending_count"],
            "total_count": track["total_count"],
            "tasks": pending,
            "next_tasks": active_pending or pending,
            "recent_task": {key: recent_task[key] for key in ("id", "name", "due_date")} if recent_task else None,
            "due_today_count": pending_dates.count(date_text),
            "overdue_count": sum(day < date_text for day in pending_dates),
        }
        active.append(entry)
    return {
        "tracks": active,
        "active_tracks": active,
        "active_track_count": len(active),
        "active_projects": active,
        "active_project_count": len(active),
    }


def _track_items(username: str, *, include_completed: bool = False) -> list[dict]:
    """Track deadlines and steps independently of homepage visibility."""
    items = []
    for track in load_tracks(username):
        if track["status"] != "active":
            continue
        track_name = track["name"]
        parts = [p.strip() for p in track_name.split("|", 1)]
        category = parts[0] if len(parts) > 1 and parts[0] else "主线"

        if track.get("due_date"):
            items.append({
                "source": "Project",
                "id": f"due-{track['id']}",
                "kind": "project_due",
                "project_id": track["id"],
                "track_id": track["id"],
                "task_id": None,
                "title": f"完成项目：{track_name}",
                "calendar_title": f"项目截止 · {track_name}",
                "project_name": track_name,
                "track_name": track_name,
                "project_category": category,
                "due_date": track["due_date"],
                "done": False,
                "flagged": bool(track.get("due_highlighted")),
                "uid": f"project-due-{track['id']}@canvas-dashboard",
            })

        for step in track["tasks"]:
            if step["done"] and not include_completed:
                continue
            legacy_ref = step.get("legacy_ref")
            task_id = step["id"]
            if isinstance(legacy_ref, str) and legacy_ref.startswith(f"project:{track['id']}:"):
                try:
                    task_id = int(legacy_ref.split(":")[2])
                except (ValueError, IndexError):
                    pass
            ref = legacy_ref or step["ref"]
            uid = step.get("uid") or f"project-task-{track['id']}-{task_id}@canvas-dashboard"
            items.append({
                "source": "Project",
                "id": f"task-{track['id']}-{task_id}",
                "todo_id": step["id"],
                "kind": "project_task",
                "project_id": track["id"],
                "track_id": track["id"],
                "task_id": task_id,
                "title": step["name"],
                "details": step.get("details", ""),
                "estimate_minutes": step.get("estimate_minutes"),
                "action_ref": ref,
                "ref": ref,
                "legacy_ref": legacy_ref,
                "calendar_title": f"{step['name']} · {track_name}",
                "project_name": track_name,
                "track_name": track_name,
                "project_category": category,
                "due_date": step["due_date"],
                "done": step["done"],
                "flagged": step["highlighted"],
                "subtasks": step["subtasks"],
                "tag_id": step.get("tag_id"),
                "tag_name": step.get("tag_name"),
                "tag_color": step.get("tag_color"),
                "tracking_state": step.get("tracking_state", "active"),
                "snooze_until": step.get("snooze_until"),
                "last_reviewed_at": step.get("last_reviewed_at"),
                "is_deferred": step.get("is_deferred", False),
                "created_at": step.get("created_at"),
                "updated_at": step["updated_at"],
                "completed_at": step.get("completed_at"),
                "completed_archived": bool(step.get("completed_archived", False)),
                "uid": uid,
            })
    return items


def todo_items(
    username: str,
    today: date | None = None,
    *,
    include_completed: bool = False,
    completed_retention_days: int | None = None,
    exclude_archived: bool = False,
) -> list[dict]:
    from platform_state import is_completed_expired

    target = today or datetime.now(CST).date()
    now_ref = (
        datetime.combine(today, datetime.max.time().replace(microsecond=0), tzinfo=CST)
        if today is not None
        else datetime.now(CST)
    )
    horizon = (target + timedelta(days=3)).isoformat()
    result = []
    for item in _track_items(username, include_completed=include_completed):
        if item["done"]:
            if exclude_archived and item.get("completed_archived"):
                continue
            if completed_retention_days is not None and completed_retention_days > 0:
                ts = (
                    item.get("completed_at")
                    or item.get("updated_at")
                    or item.get("due_date")
                    or item.get("created_at")
                )
                if is_completed_expired(ts, completed_retention_days, now_ref):
                    continue
        due = item["due_date"]
        if item["done"] or item["flagged"] or (due and due <= horizon):
            ref = item.get("action_ref") or f"project_due:{item['project_id']}"
            result.append({**item, "ref": ref, "action_ref": ref, "is_today": bool(item["flagged"])})
    return result


def calendar_items(username: str) -> list[dict]:
    """Publish actual deadlines with stable UIDs."""
    return [item for item in _track_items(username) if item["due_date"]]
