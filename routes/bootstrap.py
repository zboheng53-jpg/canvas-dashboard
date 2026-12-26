"""Aggregated first-screen bootstrap endpoint with weak ETag / 304 support."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta
import hashlib
import json
import os
import threading
import time

from flask import Blueprint, Response, jsonify, request, session

import dashboard_preferences
import http_sync
import platform_http
import platform_sync
import project_store
import recurring_todo_store
import tag_store
import tongji_oj_client
import zhihuishu_store
from action_contract import is_deferred
from external_subtasks import _key as _subtask_key
from platform_state import build_platform_todos_response
from services.academic import _check_today_holiday, get_term_info
from services.workspace import (
    _custom_action_ref,
    _enrich_recurring_series,
    _project_todo_fields,
    _project_todo_items,
    _purge_expired_completed_custom_todos,
    _workspace_agenda,
)
from storage import read_json_file
from user_paths import user_dir
from web_common import CST, api_error

bp = Blueprint("bootstrap", __name__)

_WEEKDAYS = (
    "\u661f\u671f\u4e00",
    "\u661f\u671f\u4e8c",
    "\u661f\u671f\u4e09",
    "\u661f\u671f\u56db",
    "\u661f\u671f\u4e94",
    "\u661f\u671f\u516d",
    "\u661f\u671f\u65e5",
)

_CACHE_FILENAMES = {
    "canvas": "canvas_cache.json",
    "haoke": "haoke_cache.json",
    "zhixuemeng": "zhixuemeng_cache.json",
    "zhihuishu": "zhihuishu_cache.json",
    "ketangpai": "ketangpai_cache.json",
    "tongjioj": "tongjioj_cache.json",
}

_BOOTSTRAP_CACHE_MAX_ENTRIES = 2048
_bootstrap_cache_lock = threading.Lock()
_bootstrap_cache: OrderedDict[tuple[str, str, int], bytes] = OrderedDict()


def clear_bootstrap_cache() -> None:
    with _bootstrap_cache_lock:
        _bootstrap_cache.clear()


def _cache_get(key: tuple[str, str, int]) -> bytes | None:
    with _bootstrap_cache_lock:
        value = _bootstrap_cache.get(key)
        if value is not None:
            _bootstrap_cache.move_to_end(key)
        return value


def _cache_put(key: tuple[str, str, int], value: bytes) -> None:
    with _bootstrap_cache_lock:
        _bootstrap_cache[key] = value
        _bootstrap_cache.move_to_end(key)
        while len(_bootstrap_cache) > _BOOTSTRAP_CACHE_MAX_ENTRIES:
            _bootstrap_cache.popitem(last=False)


def _tjoj_is_refreshing(username: str) -> bool:
    with tongji_oj_client._refresh_lock:
        return username in tongji_oj_client._refresh_jobs


def _normalize_etag(tag: str) -> str:
    tag = tag.strip()
    if tag.startswith("W/") or tag.startswith("w/"):
        tag = tag[2:].strip()
    return tag


def _if_none_match_hit(header_value: str | None, current_etag: str) -> bool:
    if not header_value:
        return False
    target = _normalize_etag(current_etag)
    for part in header_value.split(","):
        token = part.strip()
        if not token:
            continue
        if token == "*":
            return True
        if _normalize_etag(token) == target:
            return True
    return False


def _compute_bootstrap_etag(
    username: str,
    today_iso: str,
    campus: str,
    dashboard_app,
) -> str:
    u_dir = user_dir(username)
    file_entries: list[str] = []
    try:
        with os.scandir(u_dir) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                file_entries.append(f"{entry.name}:{st.st_mtime_ns}:{st.st_size}:{st.st_ino}")
    except FileNotFoundError:
        pass
    file_entries.sort()

    cached_weather = dashboard_app._weather_cache.get(campus, {})
    weather_sig = (
        f"{bool(cached_weather.get('data'))}:"
        f"{cached_weather.get('cached_at', 0)}:"
        f"{cached_weather.get('retry_at', 0)}:"
        f"{http_sync.is_refreshing('__system__', 'weather', campus)}"
    )
    refresh_sig = (
        f"{dashboard_app.is_canvas_refreshing(username)}:"
        f"{dashboard_app.is_haoke_refreshing(username)}:"
        f"{http_sync.is_refreshing(username, 'zhixuemeng')}:"
        f"{http_sync.is_refreshing(username, 'ketangpai')}:"
        f"{_tjoj_is_refreshing(username)}"
    )
    raw = "|".join([username, today_iso, campus, weather_sig, refresh_sig, *file_entries])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f'W/"{digest}"'


def _attach_subtasks_from_records(records: dict, source: str, payload: dict) -> dict:
    result = dict(payload)
    for list_key in ("data", "items"):
        if list_key in result and isinstance(result[list_key], list):
            result[list_key] = [
                {
                    **item,
                    "subtasks": list(
                        records.get(_subtask_key(source, item.get("id")), {}).get("subtasks", [])
                    ),
                }
                if isinstance(item, dict)
                else item
                for item in result[list_key]
            ]
    return result


def _effective_connection_state(sync_platforms: dict, platform: str, has_creds: bool) -> str:
    recorded = sync_platforms[platform]["connection_state"]
    if recorded == "needs_reauth":
        return "needs_reauth"
    return "connected" if has_creds else recorded


def _build_sync_summary(
    sync_platforms: dict,
    platform: str,
    *,
    connection_state: str | None = None,
    has_cache: bool = False,
    refreshing: bool = False,
) -> dict:
    status = dict(sync_platforms[platform])
    if status["connection_state"] == "unconfigured" and connection_state in platform_sync.CONNECTION_STATES:
        status["connection_state"] = connection_state
        status["data_state"] = "cached" if has_cache else status["data_state"]
    if status["connection_state"] == "disconnected":
        status["data_state"] = "cached" if has_cache else "unavailable"
    elif has_cache and status["data_state"] == "unavailable":
        status["data_state"] = "cached"
    return {
        key: status[key]
        for key in (
            "connection_state",
            "data_state",
            "last_attempt_at",
            "last_success_at",
            "consecutive_failures",
            "error_code",
            "error_message",
        )
    } | {"refreshing": bool(refreshing)}


def _build_weather(campus: str, dashboard_app) -> dict:
    cached = dashboard_app._weather_cache.get(campus, {})
    now_ts = time.time()
    if (
        now_ts - cached.get("cached_at", 0) >= dashboard_app.WEATHER_CACHE_TTL_SECONDS
        and now_ts >= cached.get("retry_at", 0)
    ):
        http_sync.submit_http_sync(
            "__system__",
            "weather",
            lambda: dashboard_app._refresh_weather(campus),
            job_type=campus,
            system=True,
        )
    result = dict(cached.get("data") or {"ok": False, "error": "天气暂不可用"})
    result["pending"] = http_sync.is_refreshing("__system__", "weather", campus)
    return result


def _build_custom_todos(
    username: str,
    *,
    now_cst: datetime,
    today_iso: str,
    retention_days: int,
    tags_by_id: dict,
    tracks_by_id: dict,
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
        for t in _purge_expired_completed_custom_todos(username, retention_days, now=now_cst)
    ]

    for r_item in recurring_todo_store.get_homepage_items(
        username,
        today=today,
        include_completed=True,
        completed_retention_days=retention_days,
        exclude_archived=True,
    ):
        tag = tags_by_id.get(r_item.get("tag_id")) if isinstance(r_item.get("tag_id"), int) else None
        t_state = r_item.get("tracking_state") or "active"
        snooze_until = r_item.get("snooze_until")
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
            "tracking_state": t_state,
            "snooze_until": snooze_until,
            "last_reviewed_at": r_item.get("last_reviewed_at"),
            "is_deferred": is_deferred(t_state, snooze_until, today_iso=today_iso),
            "active": True,
            "source": "custom",
            "created_at": r_item.get("series_created_at"),
            "ref": r_item["action_ref"],
        })

    todos.sort(key=lambda t: (
        1 if t["done"] else 0,
        0 if t.get("due_date") else 1,
        t.get("due_date") or "9999-99-99",
    ))
    return {
        "ok": True,
        "data": [{**t, "ref": t.get("ref") or _custom_action_ref(t)} for t in todos],
        "today": today_iso,
    }


def _build_platforms(
    username: str,
    *,
    now_cst: datetime,
    retention_days: int,
    sync_platforms: dict,
    subtask_records: dict,
    dashboard_app,
) -> dict:
    u_dir = user_dir(username)
    platforms: dict[str, dict] = {}

    # 1. Canvas (cache-only read)
    canvas_cache_path = u_dir / _CACHE_FILENAMES["canvas"]
    canvas_has_feed = dashboard_app.has_feed_url(username)
    canvas_disconnected = sync_platforms["canvas"]["connection_state"] == "disconnected"
    if canvas_disconnected and not canvas_has_feed and canvas_cache_path.exists():
        c_res = {
            "ok": True,
            "data": dashboard_app.canvas_cached_items(username),
            "cached": True,
            "disconnected": True,
            "need_setup": True,
        }
    elif not canvas_has_feed:
        c_res = {"ok": False, "error": "请先设置日历馈送源 URL", "data": [], "need_setup": True}
    else:
        cached = dashboard_app.get_canvas_cached_todos(username)
        if cached.get("ok"):
            c_res = dict(cached)
        else:
            c_res = {"ok": True, "data": [], "cached": True, "stale": True, "has_cache": False}
    c_state = dashboard_app.load_state(username)
    c_res = build_platform_todos_response(
        c_res,
        c_state,
        expire_hidden=lambda expired_ids: dashboard_app.delete_canvas_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    c_res = _attach_subtasks_from_records(subtask_records, "canvas", c_res)
    c_refreshing = dashboard_app.is_canvas_refreshing(username)
    c_res["refreshing"] = c_refreshing
    c_conn = _effective_connection_state(sync_platforms, "canvas", canvas_has_feed)
    c_res["sync"] = _build_sync_summary(
        sync_platforms,
        "canvas",
        connection_state=c_conn,
        has_cache=canvas_cache_path.exists(),
        refreshing=c_refreshing,
    )
    platforms["canvas"] = c_res

    # 2. Haoke (cache-only read)
    haoke_cache_path = u_dir / _CACHE_FILENAMES["haoke"]
    haoke_has_creds = dashboard_app.has_haoke_credentials(username)
    h_res = None
    if haoke_has_creds:
        cached = dashboard_app.get_haoke_cached_todos(username)
        if cached is not None:
            h_res = dict(cached)
    if h_res is None:
        if not haoke_has_creds and haoke_cache_path.exists():
            h_res = dict(dashboard_app.get_haoke_cached_todos(username) or {"ok": True, "data": []})
            h_res.update(disconnected=True, need_setup=True, refreshing=False)
        elif haoke_has_creds:
            h_res = {
                "ok": True,
                "data": [],
                "cached": True,
                "stale": True,
                "need_setup": False,
                "refreshing": dashboard_app.is_haoke_refreshing(username),
                "has_cache": False,
            }
        else:
            h_res = {"ok": False, "error": "未配置好课账号", "need_setup": True, "data": []}
    h_res = dict(h_res)
    h_refreshing = dashboard_app.is_haoke_refreshing(username)
    h_res["refreshing"] = h_refreshing
    if h_res.get("ok") is False and "code" not in h_res:
        h_res["code"] = dashboard_app._haoke_default_error_code(h_res)
    h_state = dashboard_app.load_haoke_state(username)
    h_res = build_platform_todos_response(
        h_res,
        h_state,
        expire_hidden=lambda expired_ids: dashboard_app.delete_haoke_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    h_res = _attach_subtasks_from_records(subtask_records, "haoke", h_res)
    h_conn = _effective_connection_state(sync_platforms, "haoke", haoke_has_creds)
    h_res["sync"] = _build_sync_summary(
        sync_platforms,
        "haoke",
        connection_state=h_conn,
        has_cache=haoke_cache_path.exists(),
        refreshing=h_refreshing,
    )
    platforms["haoke"] = h_res

    # 3. Zhixuemeng (cache-only read)
    zxm_cache_path = u_dir / _CACHE_FILENAMES["zhixuemeng"]
    zxm_course = dashboard_app.get_selected_course(username)
    z_res = platform_http.cached_assignments(username, "zhixuemeng", zxm_course)
    z_state = dashboard_app.load_zxm_state(username)
    z_res = build_platform_todos_response(
        z_res,
        z_state,
        items_key="items",
        expire_hidden=lambda expired_ids: dashboard_app.delete_zxm_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    z_res = _attach_subtasks_from_records(subtask_records, "zhixuemeng", z_res)
    z_has_tok = dashboard_app.has_zxm_token(username)
    z_conn = _effective_connection_state(sync_platforms, "zhixuemeng", z_has_tok)
    z_res["sync"] = _build_sync_summary(
        sync_platforms,
        "zhixuemeng",
        connection_state=z_conn,
        has_cache=zxm_cache_path.exists(),
        refreshing=http_sync.is_refreshing(username, "zhixuemeng"),
    )
    platforms["zhixuemeng"] = z_res

    # 4. Zhihuishu (cache-only read)
    zhs_cache_path = u_dir / _CACHE_FILENAMES["zhihuishu"]
    zhs_status = zhihuishu_store.load_status(username)
    zhs_state = zhihuishu_store.load_state(username)
    zhs_cache = zhihuishu_store.load_cache(username)
    if zhs_status.get("session") in ("not_logged_in", "need_relogin") and not zhs_cache["items"]:
        zhs_res = {
            "ok": False,
            "need_setup": True,
            "status": zhs_status,
            "data": [],
            "hidden": zhs_state["hidden"],
            "highlighted": zhs_state["highlighted"],
            "deleted": zhs_state["deleted"],
        }
        zhs_conn = (
            "needs_reauth"
            if zhs_status.get("session") == "need_relogin"
            else sync_platforms["zhihuishu"]["connection_state"]
        )
    else:
        zhs_res = {
            "ok": True,
            "need_setup": zhs_status.get("session") in ("not_logged_in", "need_relogin"),
            "data": zhs_cache["items"],
            "stale": zhs_cache["stale"],
            "fetched_at": zhs_cache["fetched_at"],
            "status": zhs_status,
        }
        zhs_res = build_platform_todos_response(
            zhs_res,
            zhs_state,
            now=now_cst,
            completed_retention_days=retention_days,
        )
        zhs_res = _attach_subtasks_from_records(subtask_records, "zhihuishu", zhs_res)
        zhs_conn = (
            "connected"
            if zhs_status.get("session") == "active"
            else sync_platforms["zhihuishu"]["connection_state"]
        )
    zhs_res["sync"] = _build_sync_summary(
        sync_platforms,
        "zhihuishu",
        connection_state=zhs_conn,
        has_cache=zhs_cache_path.exists(),
        refreshing=False,
    )
    platforms["zhihuishu"] = zhs_res

    # 5. Ketangpai (cache-only read)
    ktp_cache_path = u_dir / _CACHE_FILENAMES["ketangpai"]
    k_res = platform_http.cached_assignments(username, "ketangpai", "")
    k_state = dashboard_app.load_ktp_state(username)
    k_res = build_platform_todos_response(
        k_res,
        k_state,
        items_key="items",
        expire_hidden=lambda expired_ids: dashboard_app.delete_ktp_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    k_res = _attach_subtasks_from_records(subtask_records, "ketangpai", k_res)
    k_has_tok = dashboard_app.has_ktp_token(username)
    k_conn = _effective_connection_state(sync_platforms, "ketangpai", k_has_tok)
    k_res["sync"] = _build_sync_summary(
        sync_platforms,
        "ketangpai",
        connection_state=k_conn,
        has_cache=ktp_cache_path.exists(),
        refreshing=http_sync.is_refreshing(username, "ketangpai"),
    )
    platforms["ketangpai"] = k_res

    # 6. Tongji OJ (cache-only read)
    tjoj_cache_path = u_dir / _CACHE_FILENAMES["tongjioj"]
    t_res = tongji_oj_client.get_cached_assignments(username)
    t_state = dashboard_app.load_tjoj_state(username)
    t_res = build_platform_todos_response(
        t_res,
        t_state,
        items_key="items",
        expire_hidden=lambda expired_ids: dashboard_app.delete_tjoj_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    t_res = _attach_subtasks_from_records(subtask_records, "tongjioj", t_res)
    t_has_creds = dashboard_app.has_tjoj_credentials(username)
    t_conn = _effective_connection_state(sync_platforms, "tongjioj", t_has_creds)
    t_res["sync"] = _build_sync_summary(
        sync_platforms,
        "tongjioj",
        connection_state=t_conn,
        has_cache=tjoj_cache_path.exists(),
        refreshing=t_res.get("refreshing", False),
    )
    platforms["tongjioj"] = t_res

    return platforms


@bp.route("/api/bootstrap")
def api_bootstrap():
    import app as dashboard_app

    username = session["username"]
    campus = request.args.get("campus", "siping")
    if campus not in dashboard_app.WEATHER_CAMPUSES:
        return api_error("weather_campus_invalid", "校区无效", 400)

    now_cst = dashboard_app.datetime.now(CST)
    today = now_cst.date()
    today_iso = today.isoformat()

    # Non-blocking weather cache read (triggers background refresh if stale)
    weather = _build_weather(campus, dashboard_app)

    etag = _compute_bootstrap_etag(username, today_iso, campus, dashboard_app)
    if _if_none_match_hit(request.headers.get("If-None-Match"), etag):
        return "", 304, {"ETag": etag}

    clock = {
        "time": now_cst.strftime("%H:%M:%S"),
        "date": today_iso,
        "weekday": _WEEKDAYS[now_cst.weekday()],
        "iso": now_cst.isoformat(),
    }
    clock_bytes = json.dumps(clock, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    cache_key = (str(user_dir(username)), etag, int(time.time() // 60))
    cached_tail = _cache_get(cache_key)
    if cached_tail is not None:
        return Response(
            b'{"clock":' + clock_bytes + b"," + cached_tail,
            status=200,
            mimetype="application/json",
            headers={"ETag": etag},
        )

    # Shared single reads for the whole bootstrap response
    preferences = dashboard_preferences.load(username)
    retention_days = int(
        preferences.get(
            "completed_retention_days",
            dashboard_preferences.DEFAULT_COMPLETED_RETENTION_DAYS,
        )
    )
    tags = tag_store.load_tags(username)
    tags_by_id = {t["id"]: t for t in tags}
    project_state = project_store.load_state(username)
    tracks_by_id = {t["id"]: t for t in project_state["projects"]}
    sync_platforms = platform_sync.load(username)["platforms"]
    subtask_records = read_json_file(user_dir(username) / "external_subtasks.json", {})

    # Term
    term_label, week_num, semester_start = get_term_info(now_cst)
    is_holiday, holiday_name = _check_today_holiday(now_cst)
    term = {
        "ok": True,
        "term": term_label,
        "week": week_num,
        "is_holiday": is_holiday,
        "holiday_name": holiday_name,
        "semester_start": semester_start,
    }

    # Custom & Recurring Todos
    custom_todos = _build_custom_todos(
        username,
        now_cst=now_cst,
        today_iso=today_iso,
        retention_days=retention_days,
        tags_by_id=tags_by_id,
        tracks_by_id=tracks_by_id,
    )
    recurring_store = recurring_todo_store.load_store(username)
    recurring_todos = [
        _enrich_recurring_series(s, tags_by_id)
        for s in recurring_store.get("series", [])
        if not s.get("deleted_at")
    ]

    # Projects (overview + associated todos + tracks)
    project_overview = project_store.overview(username, today=today)
    project_todos = _project_todo_items(
        username,
        include_completed=True,
        completed_retention_days=retention_days,
        exclude_archived=True,
    )
    project_todos.sort(key=lambda item: (item.get("due_date") or "9999-12-31", item["project_id"], item["id"]))
    projects = {
        "overview": project_overview,
        "todos": project_todos,
        "tracks": project_store.load_tracks(username),
        "last_viewed_project_id": project_state["last_viewed_project_id"],
    }

    # Schedule / Forward Agenda (single computation shared for schedule_today + 14-day agenda)
    raw_agenda = _workspace_agenda(username, today, today + timedelta(days=13))
    agenda = {"ok": True, **raw_agenda, "sync_status": sync_platforms}
    today_entry = raw_agenda["days"][0]
    day_timed = list(today_entry["timed"])
    day_deadlines = []
    for item in today_entry["deadlines"]:
        if item.get("deadline_time") and item["deadline_time"] != "00:00":
            day_timed.append({**item, "start_time": item["deadline_time"], "end_time": item["deadline_time"]})
        else:
            day_deadlines.append(item)
    day_timed.sort(key=lambda item: (item["start_time"], item["title"]))
    schedule_today = {
        **today_entry,
        "timed": day_timed,
        "deadlines": day_deadlines,
        "term": raw_agenda["term"],
        "updated_at": raw_agenda["updated_at"],
    }

    # 6 Platforms
    platforms = _build_platforms(
        username,
        now_cst=now_cst,
        retention_days=retention_days,
        sync_platforms=sync_platforms,
        subtask_records=subtask_records,
        dashboard_app=dashboard_app,
    )
    reauth_platforms = [
        p
        for p in platform_sync.PLATFORMS
        if platforms[p].get("sync", {}).get("connection_state") == "needs_reauth"
    ]

    rest_payload = {
        "ok": True,
        "today_shanghai": today_iso,
        "term": term,
        "weather": weather,
        "preferences": preferences,
        "tags": tags,
        "custom_todos": custom_todos,
        "recurring_todos": recurring_todos,
        "projects": projects,
        "schedule_today": schedule_today,
        "agenda": agenda,
        "platforms": platforms,
        "reauth_platforms": reauth_platforms,
    }
    rest_bytes = json.dumps(rest_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")[1:]
    _cache_put(cache_key, rest_bytes)
    return Response(
        b'{"clock":' + clock_bytes + b"," + rest_bytes,
        status=200,
        mimetype="application/json",
        headers={"ETag": etag},
    )
