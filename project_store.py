"""Atomic per-user storage for lightweight Long-Term Tracks and v3->v4 migration."""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import inspect
from pathlib import Path

from action_contract import (
    ActionConflictError,
    ActionValidationError,
    apply_tracking_fields,
    check_version,
    custom_action_ref as _custom_action_ref,
    fingerprint,
    migrate_plan,
    replay,
)
from task_state import personal_task_fields
import auth
from storage import JsonFileCorruptionError, locked_json_update, read_json_file, write_bytes_file
import tx_wal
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


def _next_todo_id(username: str, current: list[dict], base_dir: Path | None = None, *, reserve_legacy=True) -> int:
    return _reserve_todo_ids(username, current, 1, base_dir, reserve_legacy=reserve_legacy)


def _reserve_todo_ids(username: str, current: list[dict], count: int, base_dir: Path | None = None, *, reserve_legacy=True) -> int:
    meta_path = _todos_meta_file(username, base_dir=base_dir)
    current_max = max(
        (t.get("id", 0) for t in current if isinstance(t, dict) and isinstance(t.get("id"), int) and not isinstance(t.get("id"), bool)),
        default=0,
    )
    if reserve_legacy:
        for todo in current:
            ref = todo.get("legacy_ref") if isinstance(todo, dict) else None
            if isinstance(ref, str) and ref.startswith("project:"):
                task_id = ref.rsplit(":", 1)[-1]
                if task_id.isascii() and task_id.isdecimal() and len(task_id) <= 18:
                    current_max = max(current_max, int(task_id))
    selected: dict = {}

    def allocate(meta):
        stored_next = meta.get("next_id", 0) if isinstance(meta, dict) and isinstance(meta.get("next_id"), int) else 0
        selected["id"] = max(current_max + 1, stored_next)
        return {"next_id": selected["id"] + count}

    locked_json_update(meta_path, {}, allocate)
    return selected["id"]


def _emit_ledger(username: str, entity_type: str, action: str, entity_id, payload: dict | None, actor: str = "web", *, tx_id: str | None = None, event_id: str | None = None) -> None:
    import agent_ledger

    agent_ledger.emit_entity_event(
        username,
        entity_type,
        action,
        entity_id,
        payload,
        actor=actor,
        tx_id=tx_id,
        event_id=event_id,
    )


def _apply_track_ledger(ctx: tx_wal.TxContext) -> None:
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


def _parse_progress_sort_key(raw: str) -> tuple[float, str]:
    try:
        text = str(raw).strip()
        if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
            dt = datetime.fromisoformat(f"{text}T00:00:00+08:00")
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CST)
        return dt.timestamp(), text
    except (TypeError, ValueError):
        return float("-inf"), str(raw)


def _max_timestamp(values: list[str]) -> str | None:
    clean = [v for v in values if isinstance(v, str) and v.strip()]
    if not clean:
        return None
    return max(clean, key=_parse_progress_sort_key)


def derive_track_last_progress_at(track: dict, track_todos: list[dict] | None) -> str | None:
    """Derive a track's last_progress_at preferentially from completion records.

    - Authoritative: `completed_at` of currently done steps in `custom_todos.json`.
    - Historical floor: optional `track["last_progress_at"]` (from pre-R2 data,
      v3->v4 migration, or rare hard-delete/detach of a completed step).
    - Legacy fallback: when no floor is persisted and a done step lacks `completed_at`,
      fall back to `updated_at` / `created_at` / `due_date`.
    """
    done_steps = [t for t in (track_todos or []) if isinstance(t, dict) and t.get("done")]
    explicit = [t["completed_at"] for t in done_steps if t.get("completed_at")]
    floor = track.get("last_progress_at") or None
    candidates = list(explicit)
    if floor:
        candidates.append(floor)
    elif done_steps and len(explicit) < len(done_steps):
        for step in done_steps:
            if not step.get("completed_at"):
                fallback = step.get("updated_at") or step.get("created_at") or step.get("due_date")
                if fallback:
                    candidates.append(fallback)
    return _max_timestamp(candidates)


def record_track_progress_floor(username: str, track_id: int | None, timestamp: str | None) -> None:
    """Monotonically record a historical progress floor on projects.json (used only on done-step delete/detach)."""
    if not track_id or not timestamp:
        return
    ensure_migrated(username)

    def update(raw):
        state = _normalize_state(raw)
        track = _find_track(state, track_id)
        if track is None:
            return state
        existing = track.get("last_progress_at")
        if not existing or _parse_progress_sort_key(timestamp) > _parse_progress_sort_key(existing):
            track["last_progress_at"] = timestamp
        return _normalize_state(state)

    locked_json_update(_file(username), _empty_state(), update)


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


def _read_project_state(path):
    raw = read_json_file(path, _empty_state())
    projects = raw.get("projects", []) if isinstance(raw, dict) else raw
    if not isinstance(projects, list) or not all(isinstance(project, dict) for project in projects):
        raise JsonFileCorruptionError(path)
    return raw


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
    _read_or_migrate(username, _file(username, base_dir=base_dir), base_dir)


def _read_or_migrate(username: str, path: Path, base_dir: Path | None = None) -> dict:
    raw = _read_project_state(path)
    if not _needs_migration(raw):
        return raw

    lock_root = Path(base_dir).parent.parent if base_dir is not None else user_paths.DATA_DIR
    with auth.account_operation(username, data_dir=lock_root):
        raw_locked = _read_project_state(path)
        if not _needs_migration(raw_locked):
            return raw_locked

        todos_path = _todos_file(username, base_dir=base_dir)
        current_todos = read_json_file(todos_path, [])
        if not isinstance(current_todos, list) or not all(isinstance(todo, dict) for todo in current_todos):
            raise JsonFileCorruptionError(todos_path)

        bak_path = path.with_name("projects.json.v3.bak")
        if not bak_path.exists() and path.exists():
            write_bytes_file(bak_path, path.read_bytes())

        v4_state, migrated_todos = _extract_v3_migration(raw_locked)
        if migrated_todos:
            existing_refs = {
                t.get("legacy_ref")
                for t in current_todos
                if isinstance(t, dict) and t.get("legacy_ref")
            }
            pending_pre = []
            for entry in migrated_todos:
                if entry["legacy_ref"] in existing_refs:
                    continue
                pending_pre.append(entry)
                existing_refs.add(entry["legacy_ref"])
            if pending_pre:
                # Pre-reserve IDs under account_operation BEFORE locking custom_todos.json (no nested file locks).
                first_id = _reserve_todo_ids(username, current_todos, len(pending_pre), base_dir, reserve_legacy=False)

                def append_migrated(current):
                    if not isinstance(current, list):
                        raise JsonFileCorruptionError(todos_path)
                    seen = {
                        t.get("legacy_ref")
                        for t in current
                        if isinstance(t, dict) and t.get("legacy_ref")
                    }
                    to_add = [
                        {**entry, "id": todo_id}
                        for todo_id, entry in enumerate(pending_pre, first_id)
                        if entry["legacy_ref"] not in seen
                    ]
                    if to_add:
                        current.extend(to_add)
                    return current

                locked_json_update(todos_path, [], append_migrated)

        return locked_json_update(path, _empty_state(), lambda _existing: v4_state)


def load_state(username: str) -> dict:
    path = _file(username)
    raw = _read_or_migrate(username, path)
    normalized = _normalize_state(raw)
    if path.exists() and raw != normalized:
        normalized = locked_json_update(path, _empty_state(), _normalize_state)
    # Older Agent builds wrote reviews to a sidecar. Canonical reviews take precedence.
    pending_reviews = [track for track in normalized["projects"] if not track.get("last_reviewed_at")]
    reviews_path = path.with_name("track_reviews_fallback.json")
    if pending_reviews and reviews_path.exists():
        try:
            legacy_reviews = read_json_file(reviews_path, {})
        except JsonFileCorruptionError:
            legacy_reviews = {}
        if isinstance(legacy_reviews, dict):
            for track in pending_reviews:
                reviewed_at = legacy_reviews.get(str(track["id"]))
                if isinstance(reviewed_at, str) and reviewed_at:
                    track["last_reviewed_at"] = reviewed_at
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
    canonical_ref = _custom_action_ref(todo)
    ref = todo.get("legacy_ref") or canonical_ref
    track_order = todo.get("track_order")
    sort_order = track_order if isinstance(track_order, int) and not isinstance(track_order, bool) else 0
    view = {
        **personal_task_fields(todo),
        "id": todo["id"],
        "name": todo.get("text", ""),
        "text": todo.get("text", ""),
        "title": todo.get("text", ""),
        "details": todo.get("details", ""),
        "subtasks": copy.deepcopy(todo.get("subtasks") or []),
        "due_date": todo.get("due_date"),
        "highlighted": bool(todo.get("highlighted", False)),
        "track_id": todo.get("track_id"),
        "track_name": track_name,
        "track_order": track_order,
        "sort_order": sort_order,
        "uid": todo.get("uid"),
        "legacy_ref": todo.get("legacy_ref"),
        "alt_ref": canonical_ref,
        "canonical_ref": canonical_ref,
        "ref": ref,
        "tag_id": tag["id"] if tag else None,
        "tag_name": tag["name"] if tag else None,
        "tag_color": tag["color"] if tag else None,
        "last_reviewed_at": todo.get("last_reviewed_at"),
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

    value["last_progress_at"] = derive_track_last_progress_at(track, todos)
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


def load_tracks(username: str, include_deleted: bool = False, *, state: dict | None = None) -> list[dict]:
    del include_deleted
    state = load_state(username) if state is None else state
    return build_track_views(state, _load_track_todos(username), _tag_lookup(username))


def build_track_views(state: dict, todos: list[dict], tags_by_id: dict[int, dict]) -> list[dict]:
    by_track: dict[int, list[dict]] = {}
    for todo in todos:
        if isinstance(todo, dict) and todo.get("track_id") is not None:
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


def _apply_track_create_primary(ctx: tx_wal.TxContext):
    track = copy.deepcopy(ctx.payload["track"])

    def update(raw):
        state = _normalize_state(raw)
        if any(p["id"] == track["id"] for p in state["projects"]):
            return state
        state["projects"].append(copy.deepcopy(track))
        state["next_project_id"] = max(state["next_project_id"], track["id"] + 1)
        return _normalize_state(state)

    locked_json_update(_file(ctx.username), _empty_state(), update)
    return _track_view(track, [])


def _is_track_create_applied(ctx: tx_wal.TxContext) -> bool:
    tid = ctx.payload["track"]["id"]
    state = _normalize_state(read_json_file(_file(ctx.username), _empty_state()))
    return any(p["id"] == tid for p in state["projects"])


def _apply_track_replace_primary(ctx: tx_wal.TxContext):
    post_track = copy.deepcopy(ctx.payload["track"])
    tid = post_track["id"]
    expected_ts = (ctx.expected_version or {}).get("expected_updated_at")
    post_ts = post_track["updated_at"]

    def update(raw):
        state = _normalize_state(raw)
        for idx, p in enumerate(state["projects"]):
            if p["id"] == tid:
                if p.get("updated_at") == post_ts:
                    return state
                if expected_ts is not None and p.get("updated_at") != expected_ts:
                    return state
                state["projects"][idx] = copy.deepcopy(post_track)
                break
        return _normalize_state(state)

    locked_json_update(_file(ctx.username), _empty_state(), update)
    return post_track


def _is_track_replace_applied(ctx: tx_wal.TxContext) -> bool:
    post_track = ctx.payload["track"]
    state = _normalize_state(read_json_file(_file(ctx.username), _empty_state()))
    return any(
        p["id"] == post_track["id"] and p.get("updated_at") == post_track["updated_at"]
        for p in state["projects"]
    )


def _apply_track_reorder_primary(ctx: tx_wal.TxContext):
    order_map = {int(k): v for k, v in ctx.payload["order_map"].items()}
    expected_versions = {int(k): v for k, v in ctx.payload["expected_versions"].items()}
    post_ts = ctx.payload["post_updated_at"]

    def update(raw):
        state = _normalize_state(raw)
        for p in state["projects"]:
            tid = p["id"]
            if tid not in order_map:
                continue
            if p.get("updated_at") == post_ts:
                continue
            exp = expected_versions.get(tid)
            if exp is not None and p.get("updated_at") != exp:
                continue
            p["sort_order"] = order_map[tid]
            p["updated_at"] = post_ts
        return _normalize_state(state)

    locked_json_update(_file(ctx.username), _empty_state(), update)
    return True


def _is_track_reorder_applied(ctx: tx_wal.TxContext) -> bool:
    order_map = {int(k): v for k, v in ctx.payload["order_map"].items()}
    post_ts = ctx.payload["post_updated_at"]
    state = _normalize_state(read_json_file(_file(ctx.username), _empty_state()))
    by_id = {p["id"]: p for p in state["projects"]}
    return all(
        tid in by_id and by_id[tid]["sort_order"] == order and by_id[tid].get("updated_at") == post_ts
        for tid, order in order_map.items()
    )


def _apply_track_delete_primary(ctx: tx_wal.TxContext):
    project_id = ctx.payload["track_id"]

    def update(raw):
        state = _normalize_state(raw)
        state["projects"] = [p for p in state["projects"] if p["id"] != project_id]
        if state.get("last_viewed_project_id") == project_id:
            state["last_viewed_project_id"] = None
        return _normalize_state(state)

    locked_json_update(_file(ctx.username), _empty_state(), update)
    return ctx.result


def _is_track_delete_applied(ctx: tx_wal.TxContext) -> bool:
    project_id = ctx.payload["track_id"]
    state = _normalize_state(read_json_file(_file(ctx.username), _empty_state()))
    return all(p["id"] != project_id for p in state["projects"])


def _apply_track_delete_secondary(ctx: tx_wal.TxContext) -> None:
    project_id = ctx.payload["track_id"]
    keep_steps = bool(ctx.payload.get("keep_steps", False))
    now = ctx.payload["now"]
    todos_path = _todos_file(ctx.username)
    if not todos_path.exists():
        return
    current_todos = read_json_file(todos_path, [])
    if not isinstance(current_todos, list) or not any(
        isinstance(t, dict) and t.get("track_id") == project_id for t in current_todos
    ):
        return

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


def _apply_track_steps_reorder_primary(ctx: tx_wal.TxContext):
    order_map = {int(k): v for k, v in ctx.payload["order_map"].items()}
    expected_versions = {int(k): v for k, v in ctx.payload["expected_versions"].items()}
    post_ts = ctx.payload["post_updated_at"]
    reordered: list[dict] = []

    def apply(current):
        if not isinstance(current, list):
            return current
        for todo in current:
            if not isinstance(todo, dict):
                continue
            tid = todo.get("id")
            if tid not in order_map:
                continue
            if todo.get("updated_at") == post_ts:
                continue
            exp = expected_versions.get(tid)
            if exp is not None and todo.get("updated_at") != exp:
                continue
            todo["track_order"] = order_map[tid]
            todo["updated_at"] = post_ts
        by_id = {t["id"]: dict(t) for t in current if isinstance(t, dict) and t.get("id") in order_map}
        reordered[:] = [by_id[tid] for tid in sorted(order_map, key=order_map.__getitem__) if tid in by_id]
        return current

    locked_json_update(_todos_file(ctx.username), [], apply)
    return reordered


def _is_track_steps_reorder_applied(ctx: tx_wal.TxContext) -> bool:
    order_map = {int(k): v for k, v in ctx.payload["order_map"].items()}
    post_ts = ctx.payload["post_updated_at"]
    todos = read_json_file(_todos_file(ctx.username), [])
    if not isinstance(todos, list):
        return False
    by_id = {t["id"]: t for t in todos if isinstance(t, dict) and t.get("id") in order_map}
    return all(
        tid in by_id and by_id[tid].get("track_order") == order and by_id[tid].get("updated_at") == post_ts
        for tid, order in order_map.items()
    )


tx_wal.register_handler(
    "track_create",
    tx_wal.TxHandler(
        apply_primary=_apply_track_create_primary,
        is_primary_applied=_is_track_create_applied,
        apply_ledger=_apply_track_ledger,
    ),
)
tx_wal.register_handler(
    "track_update",
    tx_wal.TxHandler(
        apply_primary=_apply_track_replace_primary,
        is_primary_applied=_is_track_replace_applied,
        apply_ledger=_apply_track_ledger,
    ),
)
tx_wal.register_handler(
    "track_status",
    tx_wal.TxHandler(
        apply_primary=_apply_track_replace_primary,
        is_primary_applied=_is_track_replace_applied,
        apply_ledger=_apply_track_ledger,
    ),
)
tx_wal.register_handler(
    "track_review",
    tx_wal.TxHandler(
        apply_primary=_apply_track_replace_primary,
        is_primary_applied=_is_track_replace_applied,
        apply_ledger=_apply_track_ledger,
    ),
)
tx_wal.register_handler(
    "track_reorder",
    tx_wal.TxHandler(
        apply_primary=_apply_track_reorder_primary,
        is_primary_applied=_is_track_reorder_applied,
        apply_ledger=_apply_track_ledger,
    ),
)
tx_wal.register_handler(
    "track_delete",
    tx_wal.TxHandler(
        apply_primary=_apply_track_delete_primary,
        apply_secondary=_apply_track_delete_secondary,
        is_primary_applied=_is_track_delete_applied,
        apply_ledger=_apply_track_ledger,
    ),
)
tx_wal.register_handler(
    "track_steps_reorder",
    tx_wal.TxHandler(
        apply_primary=_apply_track_steps_reorder_primary,
        is_primary_applied=_is_track_steps_reorder_applied,
        apply_ledger=_apply_track_ledger,
    ),
)


def create_track(username: str, payload: dict, *, actor: str = "web") -> dict:
    def plan():
        ensure_migrated(username)
        state = _normalize_state(read_json_file(_file(username), _empty_state()))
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
        return tx_wal.TxPlan(
            payload={"track": track},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "track",
                "action": "created",
                "entity_id": track["id"],
                "payload": dict(track),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "projects.json",
                "entity_key": str(track["id"]),
                "expected_updated_at": None,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "projects.json", "secondary_files": [], "ledger_required": True},
            result=_track_view(track, []),
        )

    return tx_wal.execute_tx(username, "track_create", plan_fn=plan)


create_project = create_track


def update_track(username: str, track_id: int, changes: dict, *, actor: str = "web") -> dict | None:
    def plan():
        ensure_migrated(username)
        state = _normalize_state(read_json_file(_file(username), _empty_state()))
        track = _find_track(state, track_id)
        if track is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        check_version(track, changes)
        expected_ts = track.get("updated_at")
        post_track = copy.deepcopy(track)
        for field in ("name", "objective", "due_date", "due_highlighted"):
            if field in changes:
                post_track[field] = changes[field]
        post_track["updated_at"] = _next_monotonic_iso(expected_ts, _now())
        return tx_wal.TxPlan(
            payload={"track": post_track},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "track",
                "action": "updated",
                "entity_id": track_id,
                "payload": dict(post_track),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "projects.json",
                "entity_key": str(track_id),
                "expected_updated_at": expected_ts,
                "post_updated_at": post_track["updated_at"],
            },
            recovery_info={"primary_file": "projects.json", "secondary_files": [], "ledger_required": True},
            result=dict(post_track),
        )

    updated = tx_wal.execute_tx(username, "track_update", plan_fn=plan)
    if updated is None:
        return None
    return get_track(username, track_id)


update_project = update_track


def _set_track_status(username: str, track_id: int, status: str, *, actor: str = "web") -> dict | None:
    if status == "archived":
        status = "paused"

    def plan():
        ensure_migrated(username)
        state = _normalize_state(read_json_file(_file(username), _empty_state()))
        track = _find_track(state, track_id)
        if track is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        if status == "active" and track["status"] == "active":
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        if status != "active" and track["status"] != "active":
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        expected_ts = track.get("updated_at")
        now = _next_monotonic_iso(expected_ts, _now())
        post_track = copy.deepcopy(track)
        post_track["status"] = status
        post_track["updated_at"] = now
        post_track["completed_at"] = now if status == "completed" else None
        post_track["paused_at"] = now if status == "paused" else None
        if status == "active":
            active_orders = [
                item["sort_order"]
                for item in state["projects"]
                if item["status"] == "active" and item["id"] != track_id
            ]
            post_track["sort_order"] = max(active_orders, default=-1) + 1
        action_name = {"completed": "completed", "paused": "paused", "active": "reopened"}.get(status, "updated")
        return tx_wal.TxPlan(
            payload={"track": post_track},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "track",
                "action": action_name,
                "entity_id": track_id,
                "payload": dict(post_track),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "projects.json",
                "entity_key": str(track_id),
                "expected_updated_at": expected_ts,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "projects.json", "secondary_files": [], "ledger_required": True},
            result=dict(post_track),
        )

    updated = tx_wal.execute_tx(username, "track_status", plan_fn=plan)
    if updated is None:
        return None
    return get_track(username, track_id)


def complete_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    return _set_track_status(username, track_id, "completed", actor=actor)


def pause_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    return _set_track_status(username, track_id, "paused", actor=actor)


def reopen_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    return _set_track_status(username, track_id, "active", actor=actor)


def review_track(username: str, track_id: int, *, actor: str = "web") -> dict | None:
    def plan():
        ensure_migrated(username)
        state = _normalize_state(read_json_file(_file(username), _empty_state()))
        track = _find_track(state, track_id)
        if track is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        expected_ts = track.get("updated_at")
        now = _next_monotonic_iso(expected_ts, _now())
        post_track = copy.deepcopy(track)
        post_track["last_reviewed_at"] = now
        post_track["updated_at"] = now
        return tx_wal.TxPlan(
            payload={"track": post_track},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "track",
                "action": "reviewed",
                "entity_id": track_id,
                "payload": dict(post_track),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "projects.json",
                "entity_key": str(track_id),
                "expected_updated_at": expected_ts,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "projects.json", "secondary_files": [], "ledger_required": True},
            result=dict(post_track),
        )

    updated = tx_wal.execute_tx(username, "track_review", plan_fn=plan)
    if updated is None:
        return None
    return get_track(username, track_id)


complete_project = complete_track
archive_project = pause_track
reopen_project = reopen_track


def reorder_tracks(username: str, track_ids: list[int], *, actor: str = "web") -> list[dict] | None:
    def plan():
        ensure_migrated(username)
        state = _normalize_state(read_json_file(_file(username), _empty_state()))
        active = [track for track in state["projects"] if track["status"] == "active"]
        if len(track_ids) != len(set(track_ids)) or {track["id"] for track in active} != set(track_ids):
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        by_id = {track["id"]: track for track in active}
        expected_versions = {str(tid): by_id[tid].get("updated_at") for tid in track_ids}
        now = _next_monotonic_iso(expected_versions.values(), _now())
        return tx_wal.TxPlan(
            payload={
                "order_map": {str(tid): order for order, tid in enumerate(track_ids)},
                "expected_versions": expected_versions,
                "post_updated_at": now,
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "track",
                "action": "reordered",
                "entity_id": "all",
                "payload": {"track_ids": list(track_ids)},
                "actor": actor,
            }],
            recovery_info={"primary_file": "projects.json", "secondary_files": [], "ledger_required": True},
            result=True,
        )

    ok = tx_wal.execute_tx(username, "track_reorder", plan_fn=plan)
    if not ok:
        return None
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
    """Backward-compatible wrapper around record_track_progress_floor (never called on completion hot paths)."""
    record_track_progress_floor(username, track_id, timestamp or _now())


def create_task(username: str, project_id: int, payload: dict, *, actor: str = "web") -> dict | None:
    if payload.get("group_id") is not None:
        return None
    clean_payload = migrate_plan(dict(payload))
    fp_source = {
        k: v
        for k, v in payload.items()
        if k not in ("request_id", "expected_updated_at")
    }
    req_fp = fingerprint(fp_source)
    track_name_holder = {"name": ""}

    def plan():
        # load_state already migrates legacy projects under the account lock.
        state = load_state(username)
        track = _find_track(state, project_id)
        if track is None or track["status"] != "active":
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        track_name_holder["name"] = track["name"]
        current = read_json_file(_todos_file(username), [])
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(username))

        req_id = payload.get("request_id")
        if req_id:
            existing = next((t for t in current if isinstance(t, dict) and t.get("request_id") == req_id), None)
            if existing:
                if existing.get("track_id") != project_id or existing.get("request_fingerprint") != req_fp:
                    raise ActionConflictError("此 request_id 已用于不同内容；请读取已保存事项或使用新的请求标识")
                return tx_wal.TxPlan(payload={}, result=copy.deepcopy(existing), skip=True)

        now = _now()
        # Pre-reserve ID under account_operation BEFORE locking custom_todos.json (zero nested file locks).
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
        return tx_wal.TxPlan(
            payload={"todo": todo},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": "created",
                "entity_id": todo["id"],
                "payload": copy.deepcopy(todo),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "custom_todos.json",
                "entity_key": str(todo["id"]),
                "expected_updated_at": None,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "custom_todos.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(todo),
        )

    created_todo = tx_wal.execute_tx(username, "custom_todo_create", plan_fn=plan)
    if created_todo is None:
        return None
    return _step_view(created_todo, track_name_holder["name"], tags_by_id=_tag_lookup(username))


def _find_track_step(todos, project_id, task_id, *, by_todo_id=False):
    steps = [t for t in todos if isinstance(t, dict) and t.get("track_id") == project_id]
    alias_prefix = f"project:{project_id}:"
    if by_todo_id:
        matches = [t for t in steps if t.get("id") == task_id]
    else:
        matches = [t for t in steps if t.get("legacy_ref") == f"{alias_prefix}{task_id}"]
        if not matches:
            matches = [t for t in steps if t.get("id") == task_id
                       and not (t.get("legacy_ref") or "").startswith(alias_prefix)]
    if len(matches) > 1:
        raise ActionConflictError("旧步骤编号有冲突，请从最新主线视图操作")
    return matches[0] if matches else None


def update_task(username: str, project_id: int, task_id: int, changes: dict, *, actor: str = "web", by_todo_id=False) -> dict | None:
    if changes.get("group_id") is not None:
        return None
    track_name_holder = {"name": ""}

    def plan():
        state = load_state(username)
        track = _find_track(state, project_id)
        if track is None or track["status"] != "active":
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        track_name_holder["name"] = track["name"]
        current = read_json_file(_todos_file(username), [])
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(username))
        target = _find_track_step(current, project_id, task_id, by_todo_id=by_todo_id)
        if target is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        check_version(target, changes)
        expected_ts = target.get("updated_at")
        post_todo = copy.deepcopy(target)
        old_text = post_todo.get("text", "")
        new_text = changes.get("name", changes.get("text"))
        if new_text is not None and new_text != old_text and len(old_text) > 40:
            post_todo.setdefault("original_name", old_text)
        if new_text is not None:
            post_todo["text"] = new_text
        for field in ("due_date", "highlighted", "details", "planned_on", "estimate_minutes", "subtasks", "tag_id"):
            if field in changes:
                post_todo[field] = changes[field]
        now = _next_monotonic_iso(expected_ts, _now())
        if "done" in changes:
            post_todo["done"] = bool(changes["done"])
            post_todo["completed_at"] = now if post_todo["done"] else None
            post_todo.pop("completed_archived", None)
        apply_tracking_fields(post_todo, changes, now)
        migrate_plan(post_todo)
        post_todo["updated_at"] = now
        action_name = "completed" if "done" in changes and post_todo.get("done") else ("reopened" if "done" in changes else "updated")
        # NOTE: Completing or undoing a track step does NOT touch projects.json!
        return tx_wal.TxPlan(
            payload={
                "todo_id": post_todo["id"],
                "post_todo": post_todo,
                "post_updated_at": now,
                "detach_progress_floor": None,
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": action_name,
                "entity_id": post_todo["id"],
                "payload": copy.deepcopy(post_todo),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "custom_todos.json",
                "entity_key": str(post_todo["id"]),
                "expected_updated_at": expected_ts,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "custom_todos.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(post_todo),
        )

    updated_todo = tx_wal.execute_tx(username, "custom_todo_update", plan_fn=plan)
    if updated_todo is None:
        return None
    tags = _tag_lookup(username) if isinstance(updated_todo.get("tag_id"), int) else None
    return _step_view(updated_todo, track_name_holder["name"], tags_by_id=tags)


def delete_task(username: str, project_id: int, task_id: int, changes: dict | None = None, *, actor: str = "web", by_todo_id=False) -> bool:
    changes = changes or {}

    def plan():
        ensure_migrated(username)
        state = load_state(username)
        track = _find_track(state, project_id)
        if track is None:
            return tx_wal.TxPlan(payload={}, result=False, skip=True)
        current = read_json_file(_todos_file(username), [])
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(username))
        target = _find_track_step(current, project_id, task_id, by_todo_id=by_todo_id)
        if target is None:
            return tx_wal.TxPlan(payload={}, result=False, skip=True)
        check_version(target, changes)
        progress_floor = None
        if target.get("done"):
            floor_ts = target.get("completed_at") or target.get("updated_at") or target.get("created_at") or target.get("due_date")
            if floor_ts:
                progress_floor = {"track_id": project_id, "timestamp": floor_ts}
        return tx_wal.TxPlan(
            payload={
                "todo_id": target["id"],
                "progress_floor": progress_floor,
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "custom_todo",
                "action": "deleted",
                "entity_id": _custom_action_ref(target),
                "payload": {"id": target["id"]},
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
            result=True,
        )

    return bool(tx_wal.execute_tx(username, "custom_todo_delete", plan_fn=plan))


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

    if operation == "restore":
        return get_track(username, project_id)

    def plan():
        state = load_state(username)
        track = _find_track(state, project_id)
        if track is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        check_version(track, changes)
        todos_path = _todos_file(username)
        todos = read_json_file(todos_path, []) if todos_path.exists() else []
        if not isinstance(todos, list):
            raise JsonFileCorruptionError(todos_path)
        track_todos = [t for t in todos if isinstance(t, dict) and t.get("track_id") == project_id]
        snapshot = _track_view(track, track_todos, tags_by_id=_tag_lookup(username))
        now = _now()
        return tx_wal.TxPlan(
            payload={
                "track_id": project_id,
                "keep_steps": bool(keep_steps),
                "now": now,
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "track",
                "action": "deleted",
                "entity_id": project_id,
                "payload": {"id": project_id, "name": track["name"]},
                "actor": actor,
            }],
            expected_version={
                "entity_file": "projects.json",
                "entity_key": str(project_id),
                "expected_updated_at": track.get("updated_at"),
                "post_updated_at": now,
            },
            recovery_info={
                "primary_file": "projects.json",
                "secondary_files": ["custom_todos.json"] if track_todos else [],
                "ledger_required": True,
            },
            result=snapshot,
        )

    return tx_wal.execute_tx(username, "track_delete", plan_fn=plan)


delete_track = manage_record


def reorder_tasks(username: str, project_id: int, placements: list, *, actor: str = "web") -> list[dict] | None:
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

    track_name_holder = {"name": ""}

    def plan():
        ensure_migrated(username)
        state = load_state(username)
        track = _find_track(state, project_id)
        if track is None or track["status"] != "active":
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        track_name_holder["name"] = track["name"]
        current = read_json_file(_todos_file(username), [])
        if not isinstance(current, list):
            raise JsonFileCorruptionError(_todos_file(username))
        track_steps = [t for t in current if isinstance(t, dict) and t.get("track_id") == project_id]
        if len(track_steps) != len(ids):
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        matched = []
        seen_ids = set()
        for raw_id in ids:
            step = _find_track_step(track_steps, project_id, raw_id)
            if step is None or step["id"] in seen_ids:
                return tx_wal.TxPlan(payload={}, result=None, skip=True)
            seen_ids.add(step["id"])
            matched.append(step)
        expected_versions = {str(step["id"]): step.get("updated_at") for step in matched}
        now = _next_monotonic_iso(expected_versions.values(), _now())
        return tx_wal.TxPlan(
            payload={
                "track_id": project_id,
                "order_map": {str(step["id"]): order for order, step in enumerate(matched)},
                "expected_versions": expected_versions,
                "post_updated_at": now,
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "track",
                "action": "steps_reordered",
                "entity_id": project_id,
                "payload": {"track_id": project_id},
                "actor": actor,
            }],
            recovery_info={"primary_file": "custom_todos.json", "secondary_files": [], "ledger_required": True},
            result=None,
        )

    reordered = tx_wal.execute_tx(username, "track_steps_reorder", plan_fn=plan)
    if reordered is None:
        return None
    tags_by_id = _tag_lookup(username)
    return [_step_view(t, track_name_holder["name"], tags_by_id=tags_by_id) for t in reordered]


def overview(username: str, today: date | None = None, *, tracks: list[dict] | None = None) -> dict:
    target = today or datetime.now(CST).date()
    date_text = target.isoformat()
    active = []
    for track in load_tracks(username) if tracks is None else tracks:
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


def _track_items(username: str, *, include_completed: bool = False, tracks: list[dict] | None = None) -> list[dict]:
    """Track deadlines and steps independently of homepage visibility."""
    items = []
    for track in load_tracks(username) if tracks is None else tracks:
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
                "alt_ref": step["alt_ref"],
                "canonical_ref": step["canonical_ref"],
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
                "task_status": step["task_status"],
                "deadline": step["deadline"],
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
    tracks: list[dict] | None = None,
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
    for item in _track_items(username, include_completed=include_completed, tracks=tracks):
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
