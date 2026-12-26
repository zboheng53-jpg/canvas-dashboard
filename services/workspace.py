"""Shared workspace operations and projections used by browser and Agent routes."""
import canvas_auth
import haoke_client
import ketangpai_client
import platform_sync
import project_store
import re
import recurring_todo_store
import schedule_store
import tag_store
import tongji_oj_client
import workspace_agenda
from platform_state import include_completed_items, is_completed_expired
from platforms.base import normalize_item_type
from task_state import (
    normalize_remote_status,
    parse_due_shanghai,
    resolve_task_state,
)
import zhihuishu_store
import zhixuemeng_client
from action_contract import (
    ActionValidationError,
    action_fields,
    apply_tracking_fields,
    check_version,
    fingerprint,
    is_deferred,
    migrate_plan,
    replay,
    short_title,
)
from canvas_auth import cached_items as canvas_cached_items, has_feed_url, load_state, resolve_item_id as resolve_canvas_item_id, update_state
from datetime import date, datetime, timedelta
from flask import jsonify, request, session
from haoke_client import (
    has_credentials as has_haoke_credentials,
    load_state as load_haoke_state,
    update_state as update_haoke_state,
)
from ketangpai_client import (
    has_token as has_ktp_token,
    load_state as load_ktp_state,
    update_state as update_ktp_state,
)
from services.academic import get_term_info
from storage import locked_json_update, read_json_file, write_json_file
from tongji_oj_client import (
    has_credentials as has_tjoj_credentials,
    load_state as load_tjoj_state,
    update_state as update_tjoj_state,
)
from user_paths import user_dir
from web_common import CST, api_error, invalid_request_response, read_json_request
from zhixuemeng_client import (
    has_token as has_zxm_token,
    load_state as load_zxm_state,
    update_state as update_zxm_state,
)


def _todos_file(username):
    return user_dir(username) / "custom_todos.json"


def _todo_timestamp():
    return datetime.now(CST).isoformat()


def _emit_ledger(username, entity_type, action, entity_id, payload=None, actor="web"):
    try:
        import agent_ledger
        emit = getattr(agent_ledger, "record_entity_event", None)
        if emit:
            emit(username, entity_type, action, entity_id, payload, actor=actor)
    except Exception:
        pass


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
    t_state = todo.get("tracking_state") or "active"
    snooze_until = todo.get("snooze_until")
    active = True if track_id is None else bool(track and track.get("status") == "active")
    return {
        **todo,
        "tag_id": tag["id"] if tag else None,
        "tag_name": tag["name"] if tag else None,
        "tag_color": tag["color"] if tag else None,
        "track_id": track_id,
        "track_name": track["name"] if track else None,
        "track_status": track["status"] if track else None,
        "active": active,
        "tracking_state": t_state,
        "snooze_until": snooze_until,
        "last_reviewed_at": todo.get("last_reviewed_at"),
        "completed_archived": bool(todo.get("completed_archived", False)),
        "is_deferred": False if todo.get("done") else is_deferred(t_state, snooze_until, today_iso=today_iso),
    }


def _plain_custom_completed_ts(todo: dict) -> str | None:
    return (
        todo.get("completed_at")
        or todo.get("updated_at")
        or todo.get("due_date")
        or todo.get("created_at")
    )


def _purge_expired_completed_custom_todos(username: str, retention_days: int | None, now: datetime | None = None) -> list[dict]:
    todos = _load_todos(username)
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

    deleted_ids: list[int] = []

    def remove_expired(current):
        remaining = []
        for t in _normalize_todos(current):
            if (
                t.get("done")
                and t.get("track_id") is None
                and is_completed_expired(_plain_custom_completed_ts(t), retention_days, now_ref)
            ):
                deleted_ids.append(t["id"])
            else:
                remaining.append(t)
        return remaining

    remaining = locked_json_update(_todos_file(username), [], remove_expired)
    for tid in deleted_ids:
        _emit_ledger(username, "custom_todo", "deleted", f"custom:{tid}", {"id": tid}, actor="system")
    return _normalize_todos(remaining)


def clear_completed_todos(username: str, *, actor: str = "web") -> dict:
    """Delete plain completed custom todos and archive completed track/recurring/platform items."""
    project_store.ensure_migrated(username, base_dir=user_dir(username))
    deleted_ids: list[int] = []
    archived_track_count = {"value": 0}

    def apply_todos(current):
        remaining = []
        for t in _normalize_todos(current):
            if t.get("done") and t.get("track_id") is None:
                deleted_ids.append(t["id"])
                continue
            if t.get("done") and t.get("track_id") is not None and not t.get("completed_archived"):
                t["completed_archived"] = True
                archived_track_count["value"] += 1
            remaining.append(t)
        return remaining

    locked_json_update(_todos_file(username), [], apply_todos)
    for tid in deleted_ids:
        _emit_ledger(username, "custom_todo", "deleted", f"custom:{tid}", {"id": tid}, actor=actor)

    archived_recurring_count = recurring_todo_store.archive_completed_occurrences(username)
    archived_platform_count = 0
    for source in ("canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"):
        store, _ = _platform_state_store(username, source, "0")
        archive_fn = getattr(store, "archive_completed", None)
        if callable(archive_fn):
            archived_platform_count += int(archive_fn(username) or 0)

    deleted_custom_count = len(deleted_ids)
    total_cleared = (
        deleted_custom_count
        + archived_track_count["value"]
        + archived_recurring_count
        + archived_platform_count
    )
    return {
        "deleted_custom_count": deleted_custom_count,
        "archived_track_count": archived_track_count["value"],
        "archived_recurring_count": archived_recurring_count,
        "archived_platform_count": archived_platform_count,
        "total_cleared": total_cleared,
    }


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


def _calendar_items(username, category=None):
    now = datetime.now(CST)
    items = []
    cat_key = CATEGORY_ALIASES.get((category or "all").strip().lower(), "all")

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

        def is_eligible(platform, legacy_default):
            if platform_sync.is_calendar_eligible(username, platform, legacy_default=legacy_default):
                return True
            status = platform_sync.get(username, platform)
            if status.get("connection_state") == "disconnected":
                return False
            if platform == "canvas" and has_feed_url(username):
                return True
            if platform == "haoke" and has_haoke_credentials(username):
                return True
            if platform == "zhixuemeng" and has_zxm_token(username):
                return True
            if platform == "zhihuishu" and zhihuishu_store.has_cookies(username):
                return True
            if platform == "ketangpai" and has_ktp_token(username):
                return True
            if platform == "tongjioj" and has_tjoj_credentials(username):
                return True
            return status.get("connection_state") == "connected"

        def add_cached(source, platform, cached_items, state, legacy_connected):
            if not is_eligible(platform, legacy_connected):
                return
            hidden = set(state.get("hidden", []))
            deleted = set(state.get("deleted", []))
            completed = set(state.get("completed", []))
            reopened = set(state.get("reopened", []))
            overrides = state.get("overrides", {}) if isinstance(state.get("overrides", {}), dict) else {}
            for item in cached_items:
                item_id = item.get("id")
                override = overrides.get(str(item_id), {})
                due_ts = override.get("due_ts", item.get("due_ts"))
                due_at = _parse_calendar_due(due_ts)
                due_date = item.get("due_date")
                if item_id in deleted or str(item_id) in deleted:
                    continue
                is_ignored = item_id in hidden or str(item_id) in hidden
                local_completion = (
                    "completed"
                    if (item_id in completed or str(item_id) in completed)
                    else ("reopened" if (item_id in reopened or str(item_id) in reopened) else "none")
                )
                remote_status = normalize_remote_status(
                    item.get("remote_status"),
                    raw_done=item.get("done") if "done" in item else None,
                )
                resolved = resolve_task_state(
                    is_platform=True,
                    remote_status=remote_status,
                    local_completion=local_completion,
                    ignored=is_ignored,
                )
                if resolved.is_ignored or resolved.is_done:
                    continue
                if due_at is not None:
                    if due_at < now - timedelta(days=30):
                        continue
                elif due_date:
                    try:
                        d = date.fromisoformat(str(due_date))
                        if d < (now - timedelta(days=30)).date():
                            continue
                    except ValueError:
                        continue
                else:
                    continue
                items.append({
                    "source": source,
                    "id": item_id,
                    "title": override.get("title", item.get("title")),
                    "due_ts": due_ts,
                    "due_date": due_date,
                    "course": item.get("course"),
                    "url": item.get("url"),
                })

        add_cached("Canvas", "canvas", canvas_cached_items(username), load_state(username), True)
        add_cached("Haoke", "haoke", read_json_file(user_dir(username) / "haoke_cache.json", []), load_haoke_state(username), True)
        zxm_cache = read_json_file(user_dir(username) / "zhixuemeng_cache.json", {})
        add_cached("Zhixuemeng", "zhixuemeng", zxm_cache.get("items", []) if isinstance(zxm_cache, dict) else [], load_zxm_state(username), True)
        zhs_cache = zhihuishu_store.load_cache(username)
        add_cached("Zhihuishu", "zhihuishu", zhs_cache["items"], zhihuishu_store.load_state(username), True)
        ktp_cache = read_json_file(user_dir(username) / "ketangpai_cache.json", {})
        add_cached("Ketangpai", "ketangpai", ktp_cache.get("items", []) if isinstance(ktp_cache, dict) else [], load_ktp_state(username), True)
        tjoj_cache = read_json_file(user_dir(username) / "tongjioj_cache.json", {})
        add_cached("TongjiOJ", "tongjioj", tjoj_cache.get("items", []) if isinstance(tjoj_cache, dict) else [], load_tjoj_state(username), True)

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
                        if weekday is None or not start_time or not end_time:
                            continue
                        s_loc = session.get("location") or course.get("location") or ""
                        weeks = session.get("weeks")
                        parity = session.get("parity")
                        date_start = session.get("date_start")
                        date_end = session.get("date_end")

                        if date_start and date_end:
                            try:
                                ds = date.fromisoformat(date_start)
                                de = date.fromisoformat(date_end)
                                curr = ds
                                while curr <= de:
                                    if curr.weekday() == weekday:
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

                        target_weeks = weeks if (weeks and isinstance(weeks, list)) else list(range(1, 19))
                        for w in target_weeks:
                            if parity == "odd" and w % 2 == 0:
                                continue
                            if parity == "even" and w % 2 != 0:
                                continue
                            sess_date = sem_start_date + timedelta(weeks=w - 1, days=weekday)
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
            skipped = set(item.get("skipped_dates") or [])
            try:
                curr_d = date.fromisoformat(start_limit)
                end_d = date.fromisoformat(end_limit)
                while curr_d.weekday() != weekday:
                    curr_d += timedelta(days=1)
                while curr_d <= end_d:
                    day_iso = curr_d.isoformat()
                    if day_iso not in skipped:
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


def _schedule_overlap(username, kind, payload, ignore_id=None):
    items = schedule_store.load_items(username)
    weekday = payload.get("weekday") if kind == "recurring" else date.fromisoformat(payload["date"]).weekday()
    candidate_date = date.fromisoformat(payload["date"]) if kind == "one_off" else None
    courses = schedule_store.load_courses(username)
    for course in courses.get("courses", []):
        for meeting in course.get("sessions", []):
            if candidate_date is None:
                same_day = meeting.get("weekday") == weekday
            elif meeting.get("date_start") and meeting.get("date_end"):
                same_day = meeting["date_start"] <= candidate_date.isoformat() <= meeting["date_end"]
            else:
                same_day = meeting.get("weekday") == weekday
            if same_day and payload["start_time"] < meeting.get("end_time", "") and meeting.get("start_time", "") < payload["end_time"]:
                return True
    for item in items.get("recurring", []):
        if kind == "recurring" and item.get("id") == ignore_id:
            continue
        if item.get("enabled", True) and item.get("weekday") == weekday and payload["start_time"] < item.get("end_time", "") and item.get("start_time", "") < payload["end_time"]:
            return True
    for item in items.get("one_off", []):
        if kind == "one_off" and item.get("id") == ignore_id:
            continue
        if kind == "one_off":
            same_day = item.get("date") == payload.get("date")
        else:
            same_day = date.fromisoformat(item.get("date")).weekday() == weekday if item.get("date") else False
        if same_day and payload["start_time"] < item.get("end_time", "") and item.get("start_time", "") < payload["end_time"]:
            return True
    return False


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


def _project_group_name(data):
    if data is None:
        return None
    name = (data.get("name") or "").strip()
    return name if name and len(name) <= 80 else None


def _project_status_response(project_id, operation):
    project = operation(session["username"], project_id)
    if project is None:
        return api_error("project_not_found", "项目不存在", 404)
    return jsonify({
        "ok": True,
        "project": project,
    })


def _custom_action_ref(todo):
    # A creation token prevents stale clients binding to reused legacy IDs.
    token = fingerprint({"created_at": todo.get("created_at")})[:12]
    return f"custom:{todo['id']}:{token}"


def _next_todo_id(username: str, current: list[dict]) -> int:
    meta_path = user_dir(username) / "custom_todos_meta.json"
    current_max = max(
        (t.get("id", 0) for t in current if isinstance(t.get("id"), int) and not isinstance(t.get("id"), bool)),
        default=0,
    )
    selected = {}
    def allocate(meta):
        stored_next = meta.get("next_id", 0) if isinstance(meta.get("next_id"), int) else 0
        selected["id"] = max(current_max + 1, stored_next)
        return {"next_id": selected["id"] + 1}
    locked_json_update(meta_path, {}, allocate)
    return selected["id"]


def _create_custom_action(username, data, *, actor="web"):
    if data and "request_id" not in data:
        header_key = request.headers.get("Idempotency-Key") if request else None
        if header_key and header_key.strip():
            data = dict(data, request_id=header_key.strip())
    fields = _validate_tag_and_track(username, action_fields(data), data=data)
    payload = {"text": short_title(data.get("text")), **fields}
    payload["labels"] = data.get("labels", []) if isinstance(data.get("labels", []), list) else []
    created = {}
    replayed = {"value": False}

    def add(current):
        current = _normalize_todos(current)
        existing = replay(current, payload)
        if existing:
            created.update(existing)
            replayed["value"] = True
            return current
        now = _todo_timestamp()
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
        if todo.get("track_id") is not None:
            existing_orders = [
                t.get("track_order") or 0
                for t in current
                if t.get("track_id") == todo["track_id"] and t.get("track_order") is not None
            ]
            todo["track_order"] = max(existing_orders, default=-1) + 1
            todo["uid"] = f"project-task-{todo['track_id']}-{todo_id}@canvas-dashboard"
            todo["legacy_ref"] = f"project:{todo['track_id']}:{todo_id}"
        current.append(todo)
        created.update(migrate_plan(todo))
        return current

    locked_json_update(_todos_file(username), [], add)
    if not replayed["value"]:
        _emit_ledger(username, "custom_todo", "created", f"custom:{created['id']}", created, actor=actor)
    enriched = _project_todo_fields(username, created)
    enriched["ref"] = _custom_action_ref(created)
    return enriched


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
        custom_ref = _custom_action_ref(todo)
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
                "source": "project_due",
                "title": f"完成项目：{track['name']}",
                "details": track.get("objective", ""),
                "due_date": track["due_date"],
                "done": not active,
                "editable": False,
            })

    for todo in _aggregate_agent_todos(username, status="all", _include_focus=False):
        if todo["source"] in {"custom", "custom_subtask", "project", "recurring"}:
            continue
        due_info = parse_due_shanghai(todo.get("due_date"))
        actions.append({
            **todo,
            "ref": f"{todo['source']}:{todo['id']}",
            "due_date": due_info.due_day if due_info else None,
            "deadline_time": (None if due_info.is_date_only else due_info.effective_dt.strftime("%H:%M")) if due_info else None,
            "details": todo.get("original_title") or todo["title"],
            "editable": False,
            "active": True,
        })
    return actions


def _get_workspace_action(username, ref):
    if ref and ref.startswith("canvas:"):
        canvas_cached_items(username)
        ref = "canvas:" + resolve_canvas_item_id(username, ref[len("canvas:"):])
    if ref and ref.startswith("recurring:"):
        occ = recurring_todo_store.get_occurrence_by_ref(username, ref)
        if occ is None:
            return None
        tag = tag_store.get_tag(username, occ.get("tag_id")) if isinstance(occ.get("tag_id"), int) else None
        occ["tag_id"] = tag["id"] if tag else None
        occ["tag_name"] = tag["name"] if tag else None
        occ["tag_color"] = tag["color"] if tag else None
        return occ
    return next(
        (
            action
            for action in _workspace_actions(username)
            if (action["ref"] == ref or action.get("legacy_ref") == ref or action.get("alt_ref") == ref)
            and not action.get("deleted_at")
        ),
        None,
    )


def _workspace_agenda(username, start, end):
    _, _, semester_start = get_term_info()
    return workspace_agenda.build(username, start, end, semester_start, _workspace_actions(username, range_bounds=(start, end)))


def _project_focus_data(username):
    today = datetime.now(CST).date()
    return workspace_agenda.focus(_workspace_actions(username), today)


def _workspace_day(username, day):
    agenda = _workspace_agenda(username, day, day)
    result = agenda["days"][0]
    # Keep the old timed-deadline shape for existing clients; the range API has
    # a separate deadline band, with exact deadline_time where available.
    for item in list(result["deadlines"]):
        if item.get("deadline_time") and item["deadline_time"] != "00:00":
            result["timed"].append({**item, "start_time": item["deadline_time"], "end_time": item["deadline_time"]})
            result["deadlines"].remove(item)
    result["timed"].sort(key=lambda item: (item["start_time"], item["title"]))
    return {**result, "term": agenda["term"], "updated_at": agenda["updated_at"]}


def _workspace_agenda_response(username):
    try:
        start = date.fromisoformat(request.args.get("start") or datetime.now(CST).date().isoformat())
        end = date.fromisoformat(request.args.get("end") or (start + timedelta(days=6)).isoformat())
        if not 0 <= (end - start).days <= 62:
            raise ValueError()
    except (TypeError, ValueError):
        raise ActionValidationError("日期范围请使用 YYYY-MM-DD，最多查询 63 天") from None
    return jsonify({"ok": True, **_workspace_agenda(username, start, end),
                    "sync_status": platform_sync.load(username)["platforms"]})


def _workspace_actions_response(username):
    query = request.args.get("q", "").strip().casefold()
    actions = [a for a in _workspace_actions(username) if not a.get("deleted_at")]
    if request.args.get("status", "pending") != "all":
        actions = [a for a in actions if not a["done"] and a.get("active", True)]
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

            updated_todo = {}
            became_done = {"value": False}

            def update(current):
                now = _todo_timestamp()
                for todo in _normalize_todos(current):
                    if _custom_action_ref(todo) == ref or todo.get("legacy_ref") == ref:
                        check_version(todo, fields)
                        old_text = todo.get("text", "")
                        if "text" in fields and fields["text"] != old_text and len(old_text) > 40:
                            todo.setdefault("original_name", old_text)
                        if "track_id" in fields:
                            new_track_id = fields["track_id"]
                            if new_track_id != todo.get("track_id"):
                                if new_track_id is None:
                                    todo["track_id"] = None
                                    todo["track_order"] = None
                                else:
                                    existing_orders = [
                                        t.get("track_order") or 0
                                        for t in current
                                        if t.get("track_id") == new_track_id and t.get("track_order") is not None
                                    ]
                                    todo["track_id"] = new_track_id
                                    todo["track_order"] = max(existing_orders, default=-1) + 1
                                    if not todo.get("uid"):
                                        todo["uid"] = f"project-task-{new_track_id}-{todo['id']}@canvas-dashboard"
                        for k, v in fields.items():
                            if k not in ("expected_updated_at", "request_id", "review", "tracking_state", "snooze_until", "track_id", "done"):
                                todo[k] = v
                        apply_tracking_fields(todo, fields, now)
                        if "done" in fields:
                            was_done = bool(todo.get("done"))
                            todo["done"] = fields["done"]
                            todo["completed_at"] = now if fields["done"] else None
                            todo.pop("completed_archived", None)
                            if fields["done"] and not was_done:
                                became_done["value"] = True
                        migrate_plan(todo)
                        todo["updated_at"] = now
                        updated_todo.update(todo)
                        break
                return current

            locked_json_update(_todos_file(username), [], update)
            if updated_todo:
                if became_done["value"] and updated_todo.get("track_id"):
                    project_store.touch_track_progress(username, updated_todo["track_id"], updated_todo.get("completed_at"))
                action_name = "completed" if "done" in fields and updated_todo.get("done") else ("reopened" if "done" in fields else "updated")
                _emit_ledger(username, "custom_todo", action_name, f"custom:{updated_todo['id']}", updated_todo, actor="web")
        elif action["source"] in {"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"} and (
            {"done", "tracking_state", "snooze_until", "review"} & set(data)
        ):
            if "done" in data:
                if type(data["done"]) is not bool:
                    return invalid_request_response()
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
            if {"tracking_state", "snooze_until", "review"} & set(data):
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
            if "done" in data:
                if type(data["done"]) is not bool:
                    return invalid_request_response()
                recurring_todo_store.complete_occurrence(username, series_id, orig_due_date, data["done"])
            if "skipped" in data:
                if type(data["skipped"]) is not bool:
                    return invalid_request_response()
                recurring_todo_store.skip_occurrence(username, series_id, orig_due_date, data["skipped"])
            occ_changes = {
                k: v
                for k, v in changes.items()
                if k in ("title", "details", "due_date", "tag_id", "tracking_state", "snooze_until", "review")
            }
            if occ_changes:
                recurring_todo_store.update_occurrence(username, series_id, orig_due_date, occ_changes)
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


def _aggregate_agent_todos(username: str, source: str = "all", status: str = "pending", _include_focus: bool = True, *, include_ignored=False) -> list[dict]:
    all_todos = []
    tags_by_id = tag_store.tag_map(username)
    today_iso = datetime.now(CST).date().isoformat()

    # 1. Custom todos (standalone personal todos; track steps use project admission below)
    for t in _load_todos(username):
        if t.get("track_id") is not None:
            continue
        parent_done = bool(t.get("done"))
        tag = tags_by_id.get(t.get("tag_id")) if isinstance(t.get("tag_id"), int) else None
        t_state = t.get("tracking_state") or "active"
        snooze_until = t.get("snooze_until")
        all_todos.append({
            "id": str(t.get("id")),
            "title": t.get("text", ""),
            "ref": _custom_action_ref(t),
            "details": t.get("details", ""),
            "course": None,
            "due_date": t.get("due_date"),
            "source": "custom",
            "done": parent_done,
            "labels": t.get("labels", []),
            "tag_id": tag["id"] if tag else None,
            "tag_name": tag["name"] if tag else None,
            "tag_color": tag["color"] if tag else None,
            "tracking_state": t_state,
            "snooze_until": snooze_until,
            "last_reviewed_at": t.get("last_reviewed_at"),
            "is_deferred": is_deferred(t_state, snooze_until, today_iso=today_iso),
            "url": None,
        })
        for index, subtask in enumerate(t.get("subtasks") or [], 1):
            if isinstance(subtask, dict):
                sub_id = subtask.get("id", index)
                all_todos.append({
                    "id": f"{t.get('id')}:{sub_id}",
                    "title": subtask.get("text", ""),
                    "ref": f"{_custom_action_ref(t)}:subtask:{sub_id}",
                    "parent_ref": _custom_action_ref(t),
                    "parent_id": str(t.get("id")),
                    "course": t.get("text", ""),
                    "details": "",
                    "due_date": subtask.get("due_date"),
                    "source": "custom_subtask",
                    "done": bool(parent_done or subtask.get("done")),
                    "labels": [],
                    "url": None,
                })

    # 1.5 Recurring todos
    if source in ("all", "custom", "recurring"):
        today = datetime.now(CST).date()
        for r in recurring_todo_store.get_homepage_items(username, today=today, include_completed=status != "pending"):
            tag = tags_by_id.get(r.get("tag_id")) if isinstance(r.get("tag_id"), int) else None
            all_todos.append({
                "id": r["id"],
                "title": r["title"],
                "ref": r["action_ref"],
                "details": r.get("details", ""),
                "course": "重复待办",
                "due_date": r["due_date"],
                "source": "custom",
                "source_type": "recurring",
                "is_recurring": True,
                "series_id": r["series_id"],
                "original_due_date": r["original_due_date"],
                "done": r["done"],
                "labels": [f"↻ {r['repeat_label']}"],
                "tag_id": tag["id"] if tag else None,
                "tag_name": tag["name"] if tag else None,
                "tag_color": tag["color"] if tag else None,
                "tracking_state": r.get("tracking_state", "active"),
                "snooze_until": r.get("snooze_until"),
                "last_reviewed_at": r.get("last_reviewed_at"),
                "is_deferred": r.get("is_deferred", False),
                "url": None,
            })

    def _resolve_platform_item_type(item: dict) -> str:
        raw = item.get("item_type")
        if raw:
            return normalize_item_type(raw)
        for key in ("type", "type_raw"):
            candidate = item.get(key)
            if candidate:
                normalized = normalize_item_type(candidate)
                if normalized != "other":
                    return normalized
        return "assignment"

    # 2. Platform items
    def add_platform_items(platform_name: str, cache_file: str, state_loader):
        cache_path = user_dir(username) / cache_file
        if not cache_path.exists():
            return
        cached = canvas_cached_items(username) if platform_name == "canvas" else read_json_file(cache_path, [] if platform_name not in ("zhixuemeng", "ketangpai", "tongjioj") else {})
        items = cached.get("items", []) if isinstance(cached, dict) else (cached if isinstance(cached, list) else [])
        state = state_loader(username)
        completed_set = set(state.get("completed", []))
        reopened_set = set(state.get("reopened", []))
        hidden_set = set(state.get("hidden", []))
        deleted_set = set(state.get("deleted", []))
        overrides = state.get("overrides", {})
        tracking_map = state.get("tracking", {}) if isinstance(state.get("tracking"), dict) else {}

        for item in include_completed_items(items, state):
            item_id = item.get("id")
            is_ignored = item_id in hidden_set or str(item_id) in hidden_set
            if (
                (not include_ignored and is_ignored)
                or item_id in deleted_set
                or str(item_id) in deleted_set
            ):
                continue
            override = overrides.get(str(item_id), {}) if isinstance(overrides, dict) else {}
            title = override.get("title", item.get("title", ""))
            due_ts = override.get("due_ts", item.get("due_ts"))
            local_completion = (
                "completed"
                if (item_id in completed_set or str(item_id) in completed_set)
                else ("reopened" if (item_id in reopened_set or str(item_id) in reopened_set) else "none")
            )
            remote_status = normalize_remote_status(
                item.get("remote_status"),
                raw_done=item.get("done") if "done" in item else None,
            )
            tracking = tracking_map.get(str(item_id), {}) if isinstance(tracking_map.get(str(item_id)), dict) else {}
            t_state = tracking.get("tracking_state") or "active"
            snooze_until = tracking.get("snooze_until")
            resolved = resolve_task_state(
                is_platform=True,
                remote_status=remote_status,
                local_completion=local_completion,
                ignored=is_ignored,
                tracking_state=t_state,
                snooze_until=snooze_until,
                today_iso=today_iso,
            )
            all_todos.append({
                "id": str(item_id),
                "title": title,
                "original_title": item.get("title", ""),
                "description": item.get("description") or item.get("content") or "",
                "ignored": resolved.is_ignored,
                "note": state.get("notes", {}).get(str(item_id), ""),
                "course": item.get("course"),
                "due_date": due_ts,
                "source": platform_name,
                "item_type": _resolve_platform_item_type(item),
                "done": resolved.is_done,
                "remote_status": resolved.remote_status,
                "local_completion": resolved.local_completion,
                "unsubmitted_warning": resolved.unsubmitted_warning,
                "labels": [],
                "tracking_state": t_state,
                "snooze_until": snooze_until,
                "last_reviewed_at": tracking.get("last_reviewed_at"),
                "is_deferred": resolved.is_deferred,
                "url": item.get("url"),
            })

    add_platform_items("canvas", "canvas_cache.json", load_state)
    add_platform_items("haoke", "haoke_cache.json", load_haoke_state)
    add_platform_items("zhixuemeng", "zhixuemeng_cache.json", load_zxm_state)
    add_platform_items("zhihuishu", "zhihuishu_cache.json", zhihuishu_store.load_state)
    add_platform_items("ketangpai", "ketangpai_cache.json", load_ktp_state)
    add_platform_items("tongjioj", "tongjioj_cache.json", load_tjoj_state)

    # 3. Project tasks
    # _workspace_actions calls this with _include_focus=False only for platforms.
    # Keep project visibility out of that base collection to avoid recursion.
    for item in (_project_todo_items(username, include_completed=status != "pending") if _include_focus and source in ("all", "project") else []):
        ref = item["ref"]
        all_todos.append({
            "id": str(item["id"]),
            "title": item["title"],
            "ref": ref,
            "course": item["project_name"],
            "due_date": item.get("due_date"),
            "is_today": item.get("is_today", False),
            "subtasks": item.get("subtasks", []),
            "source": "project",
            "track_id": item.get("track_id"),
            "track_name": item.get("track_name"),
            "tag_id": item.get("tag_id"),
            "tag_name": item.get("tag_name"),
            "tag_color": item.get("tag_color"),
            "tracking_state": item.get("tracking_state", "active"),
            "snooze_until": item.get("snooze_until"),
            "last_reviewed_at": item.get("last_reviewed_at"),
            "is_deferred": item.get("is_deferred", False),
            "done": bool(item.get("done")),
            "labels": [],
            "url": None,
        })

    # Filtering
    filtered = []
    source_lower = source.lower() if source else "all"
    for item in all_todos:
        item_source = item["source"].lower()
        if source_lower != "all":
            if source_lower == "custom":
                if item_source not in ("custom", "custom_subtask"):
                    continue
            elif item_source != source_lower:
                continue
        if status == "pending" and item["done"]:
            continue
        if status == "completed" and not item["done"]:
            continue
        filtered.append(item)

    filtered.sort(key=lambda t: (
        1 if t["done"] else 0,
        0 if t.get("due_date") else 1,
        t.get("due_date") or "9999-99-99",
    ))
    return filtered


def _platform_item_exists(username: str, platform_name: str, cache_file: str, item_id: str) -> bool:
    cache_path = user_dir(username) / cache_file
    if not cache_path.exists():
        return False
    cached = canvas_cached_items(username) if platform_name == "canvas" else read_json_file(cache_path, [] if platform_name not in ("zhixuemeng", "ketangpai", "tongjioj") else {})
    items = cached.get("items", []) if isinstance(cached, dict) else (cached if isinstance(cached, list) else [])
    str_id = resolve_canvas_item_id(username, item_id) if platform_name == "canvas" else str(item_id)
    return any(str(item.get("id")) == str_id for item in items if isinstance(item, dict))


def _complete_agent_todo(username: str, todo_id: str, source: str = "custom") -> bool:
    source = (source or "custom").lower()
    if source in ("custom", "custom_subtask"):
        parent_id = None
        sub_id = None
        int_id = None
        if ":" in str(todo_id):
            parts = str(todo_id).split(":", 1)
            try:
                parent_id = int(parts[0])
                sub_id = int(parts[1])
            except ValueError:
                pass
        else:
            try:
                int_id = int(todo_id)
            except ValueError:
                int_id = None

        found = {"value": False, "todo": None}
        def update_todos(current):
            for t in _normalize_todos(current):
                if sub_id is not None:
                    if t["id"] == parent_id:
                        for s in t.get("subtasks") or []:
                            if s.get("id") == sub_id or str(s.get("id")) == str(sub_id):
                                s["done"] = True
                                t["updated_at"] = _todo_timestamp()
                                found["value"] = True
                                found["todo"] = dict(t)
                                break
                else:
                    if t["id"] == int_id or str(t["id"]) == str(todo_id):
                        t["done"] = True
                        t["completed_at"] = _todo_timestamp()
                        t.pop("completed_archived", None)
                        t["updated_at"] = _todo_timestamp()
                        found["value"] = True
                        found["todo"] = dict(t)
                        break
            return current
        locked_json_update(_todos_file(username), [], update_todos)
        if found["value"] and found["todo"]:
            todo = found["todo"]
            if todo.get("track_id") and sub_id is None:
                project_store.touch_track_progress(username, todo["track_id"], todo.get("completed_at"))
            _emit_ledger(username, "custom_todo", "completed" if sub_id is None else "updated", f"custom:{todo['id']}", todo, actor="web")
        return found["value"]

    elif source == "canvas":
        if not _platform_item_exists(username, "canvas", "canvas_cache.json", todo_id):
            return False
        update_state(username, "complete", todo_id)
        return True
    elif source == "haoke":
        if not _platform_item_exists(username, "haoke", "haoke_cache.json", todo_id):
            return False
        update_haoke_state(username, "complete", todo_id)
        return True
    elif source == "zhixuemeng":
        if not _platform_item_exists(username, "zhixuemeng", "zhixuemeng_cache.json", todo_id):
            return False
        update_zxm_state(username, "complete", todo_id)
        return True
    elif source == "zhihuishu":
        if not _platform_item_exists(username, "zhihuishu", "zhihuishu_cache.json", todo_id):
            return False
        zhihuishu_store.update_state(username, "complete", todo_id)
        return True
    elif source == "ketangpai":
        if not _platform_item_exists(username, "ketangpai", "ketangpai_cache.json", todo_id):
            return False
        update_ktp_state(username, "complete", todo_id)
        return True
    elif source == "tongjioj":
        if not _platform_item_exists(username, "tongjioj", "tongjioj_cache.json", todo_id):
            return False
        update_tjoj_state(username, "complete", todo_id)
        return True
    elif source == "recurring" or str(todo_id).startswith("recurring_"):
        parts = str(todo_id).split("_")
        if len(parts) >= 3:
            try:
                s_id = int(parts[1])
                orig_d = "_".join(parts[2:])
                recurring_todo_store.complete_occurrence(username, s_id, orig_d, True)
                return True
            except Exception:
                return False
        return False
    elif source == "project":
        due_match = re.fullmatch(r"due-(\d+)", str(todo_id))
        if due_match:
            project_id = int(due_match[1])
            return project_store.complete_project(username, project_id) is not None
        match = re.fullmatch(r"task-(\d+)-(\d+)", str(todo_id))
        if not match:
            return False
        return project_store.update_task(username, int(match[1]), int(match[2]), {"done": True}) is not None

    return False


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

