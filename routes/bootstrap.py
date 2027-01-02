"""Aggregated first-screen bootstrap endpoint with weak ETag / 304 support."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
from datetime import datetime, timedelta
import hashlib
import json
import os
import threading
import time

from flask import Blueprint, Response, current_app, jsonify, request, session

import agent_ledger
import agent_refresh
import dashboard_preferences
import http_sync
import platform_http
import platform_sync
import project_store
import recurring_todo_store
import sync_credibility
import tag_store
import tongji_oj_client
import workspace_agenda
import zhihuishu_store
from external_subtasks import _key as _subtask_key
from platform_state import build_platform_todos_response
from services.academic import _check_today_holiday, get_term_info
from services import academic, academic_changes
from services.workspace import (
    _enrich_recurring_series,
    _legacy_schedule_today,
    build_custom_todos_view,
    _workspace_agenda,
)
from storage import JsonFileCorruptionError, read_json_file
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
    view: str = "full",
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
    for path in (academic._TERM_CONFIG_FILE, academic._HOLIDAY_CACHE_FILE):
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        file_entries.append(f"{path}:{st.st_mtime_ns}:{st.st_size}:{st.st_ino}")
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
    raw = "|".join([username, today_iso, campus, view, weather_sig, refresh_sig, str(int(time.time() // 60)), *file_entries])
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


def _build_platforms(
    username: str,
    *,
    now_cst: datetime,
    retention_days: int,
    sync_platforms: dict,
    subtask_records: dict,
    dashboard_app,
) -> tuple[dict, dict]:
    u_dir = user_dir(username)
    platforms: dict[str, dict] = {}
    sync_overrides: dict[str, dict] = {}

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
        source="canvas",
        expire_hidden=lambda expired_ids: dashboard_app.delete_canvas_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    c_res = _attach_subtasks_from_records(subtask_records, "canvas", c_res)
    c_refreshing = dashboard_app.is_canvas_refreshing(username)
    c_res["refreshing"] = c_refreshing
    c_conn = _effective_connection_state(sync_platforms, "canvas", canvas_has_feed)
    sync_overrides["canvas"] = {
        "connection_state": c_conn,
        "has_cache": c_res["has_cache"] if "has_cache" in c_res else canvas_cache_path.exists(),
        "refreshing": c_refreshing,
    }
    platforms["canvas"] = c_res

    # 2. Haoke (cache-only read)
    haoke_cache_path = u_dir / _CACHE_FILENAMES["haoke"]
    haoke_has_creds = dashboard_app.has_haoke_credentials(username)
    h_res = None
    if haoke_has_creds:
        cached = dashboard_app.get_haoke_cached_todos(username, sync_status=sync_platforms["haoke"])
        if cached is not None:
            h_res = dict(cached)
    if h_res is None:
        if not haoke_has_creds and haoke_cache_path.exists():
            cached = dashboard_app.get_haoke_cached_todos(username, sync_status=sync_platforms["haoke"])
            h_res = dict(cached or {"ok": True, "data": []})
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
        source="haoke",
        expire_hidden=lambda expired_ids: dashboard_app.delete_haoke_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    h_res = _attach_subtasks_from_records(subtask_records, "haoke", h_res)
    h_conn = _effective_connection_state(sync_platforms, "haoke", haoke_has_creds)
    sync_overrides["haoke"] = {
        "connection_state": h_conn,
        "has_cache": h_res["has_cache"] if "has_cache" in h_res else haoke_cache_path.exists(),
        "refreshing": h_refreshing,
    }
    platforms["haoke"] = h_res

    # 3. Zhixuemeng (cache-only read)
    zxm_cache_path = u_dir / _CACHE_FILENAMES["zhixuemeng"]
    zxm_course = dashboard_app.get_selected_course(username)
    z_res = platform_http.cached_assignments(username, "zhixuemeng", zxm_course)
    z_state = dashboard_app.load_zxm_state(username)
    z_res = build_platform_todos_response(
        z_res,
        z_state,
        source="zhixuemeng",
        items_key="items",
        expire_hidden=lambda expired_ids: dashboard_app.delete_zxm_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    z_res = _attach_subtasks_from_records(subtask_records, "zhixuemeng", z_res)
    z_has_tok = dashboard_app.has_zxm_token(username)
    z_conn = _effective_connection_state(sync_platforms, "zhixuemeng", z_has_tok)
    sync_overrides["zhixuemeng"] = {
        "connection_state": z_conn,
        "has_cache": zxm_cache_path.exists(),
        "refreshing": http_sync.is_refreshing(username, "zhixuemeng"),
    }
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
            source="zhihuishu",
            now=now_cst,
            completed_retention_days=retention_days,
        )
        zhs_res = _attach_subtasks_from_records(subtask_records, "zhihuishu", zhs_res)
        zhs_conn = {"active": "connected", "need_relogin": "needs_reauth"}.get(
            zhs_status.get("session"), sync_platforms["zhihuishu"]["connection_state"],
        )
    sync_overrides["zhihuishu"] = {
        "connection_state": zhs_conn,
        "has_cache": zhs_cache_path.exists(),
        "refreshing": False,
    }
    platforms["zhihuishu"] = zhs_res

    # 5. Ketangpai (cache-only read)
    ktp_cache_path = u_dir / _CACHE_FILENAMES["ketangpai"]
    k_res = platform_http.cached_assignments(username, "ketangpai", "")
    k_state = dashboard_app.load_ktp_state(username)
    k_res = build_platform_todos_response(
        k_res,
        k_state,
        source="ketangpai",
        items_key="items",
        expire_hidden=lambda expired_ids: dashboard_app.delete_ktp_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    k_res = _attach_subtasks_from_records(subtask_records, "ketangpai", k_res)
    k_has_tok = dashboard_app.has_ktp_token(username)
    k_conn = _effective_connection_state(sync_platforms, "ketangpai", k_has_tok)
    sync_overrides["ketangpai"] = {
        "connection_state": k_conn,
        "has_cache": ktp_cache_path.exists(),
        "refreshing": http_sync.is_refreshing(username, "ketangpai"),
    }
    platforms["ketangpai"] = k_res

    # 6. Tongji OJ (cache-only read)
    tjoj_cache_path = u_dir / _CACHE_FILENAMES["tongjioj"]
    t_res = tongji_oj_client.get_cached_assignments(username, sync_status=sync_platforms["tongjioj"])
    t_state = dashboard_app.load_tjoj_state(username)
    t_res = build_platform_todos_response(
        t_res,
        t_state,
        source="tongjioj",
        items_key="items",
        expire_hidden=lambda expired_ids: dashboard_app.delete_tjoj_expired_hidden(username, expired_ids),
        now=now_cst,
        completed_retention_days=retention_days,
    )
    t_res = _attach_subtasks_from_records(subtask_records, "tongjioj", t_res)
    t_has_creds = dashboard_app.has_tjoj_credentials(username)
    t_conn = _effective_connection_state(sync_platforms, "tongjioj", t_has_creds)
    sync_overrides["tongjioj"] = {
        "connection_state": t_conn,
        "has_cache": tjoj_cache_path.exists(),
        "refreshing": bool(t_res.get("refreshing", False)),
    }
    platforms["tongjioj"] = t_res

    credibility = sync_credibility.evaluate_all(sync_platforms, now=now_cst, overrides=sync_overrides)
    refresh_check = agent_refresh.request_unconfirmed_refresh(username, credibility)
    for source in platform_sync.PLATFORMS:
        platforms[source]["sync"] = credibility["platforms"][source]
        if platforms[source]["sync"]["refreshing"]:
            platforms[source]["refreshing"] = True

    return platforms, credibility, refresh_check


def _overview_tracks(overview: dict) -> dict:
    tracks = []
    track_fields = ("id", "name", "due_date", "status", "completed_count", "pending_count", "total_count")
    step_fields = ("id", "title", "due_date", "highlighted", "canonical_ref")
    for track in overview["active_tracks"]:
        tracks.append({
            **{key: track[key] for key in track_fields},
            "next_tasks": [{key: step[key] for key in step_fields} for step in track["next_tasks"][:2]],
        })
    return {"active_tracks": tracks, "active_track_count": len(tracks)}


@bp.route("/api/dashboard/academic-changes", methods=["GET", "POST"])
def api_academic_changes():
    username = session["username"]
    if request.method == "POST":
        data = request.get_json(silent=True)
        if not academic_changes.valid_receipt(data):
            return api_error("invalid_cursor", "无效的查看进度", 400)
        if not academic_changes.acknowledge(username, data["cursor"], data["refs"]):
            return api_error("stale_cursor", "变化记录已更新，请刷新后重试", 409)
    else:
        academic_changes.ensure_baseline(username)
    return jsonify(ok=True, academic_changes=academic_changes.summary(username))


@bp.route("/api/bootstrap")
def api_bootstrap():
    import app as dashboard_app

    username = session["username"]
    campus = request.args.get("campus", "siping")
    if campus not in dashboard_app.WEATHER_CAMPUSES:
        return api_error("weather_campus_invalid", "校区无效", 400)
    compact = request.args.get("view") == "overview"

    now_cst = dashboard_app.datetime.now(CST)
    today = now_cst.date()
    today_iso = today.isoformat()

    # Non-blocking weather cache read (triggers background refresh if stale)
    weather = _build_weather(campus, dashboard_app)

    import tx_wal
    wal_recovered = tx_wal.ensure_recovered(username, suppress_ledger_error=True)

    include_changes = compact and wal_recovered
    if include_changes:
        try:
            academic_changes.ensure_baseline(username)
        except (JsonFileCorruptionError, agent_ledger.LedgerWriteError, OSError):
            include_changes = False
            current_app.logger.exception("Academic change progress unavailable")

    etag = _compute_bootstrap_etag(username, today_iso, campus, dashboard_app, "overview" if compact else "full")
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

    read_guard = nullcontext() if wal_recovered else tx_wal.skip_wal_recovery(user_dir(username))
    with read_guard:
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
        stored_todos = read_json_file(user_dir(username) / "custom_todos.json", [])
        recurring_store = recurring_todo_store.load_store(username)
        track_views = project_store.build_track_views(project_state, stored_todos, tags_by_id)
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
        custom_todos = build_custom_todos_view(
            username,
            now_cst=now_cst,
            today_iso=today_iso,
            retention_days=retention_days,
            tags_by_id=tags_by_id,
            tracks_by_id=tracks_by_id,
            stored_todos=stored_todos,
            recurring_store=recurring_store,
        )

        # Projects (overview + associated todos + tracks)
        project_overview = project_store.overview(username, today=today, tracks=track_views)
        project_todos = project_store.todo_items(
            username,
            today=today,
            include_completed=True,
            completed_retention_days=retention_days,
            exclude_archived=True,
            tracks=track_views,
        )
        project_todos.sort(key=lambda item: (item.get("due_date") or "9999-12-31", item["project_id"], item["id"]))
        projects = {
            "overview": _overview_tracks(project_overview) if compact else project_overview,
            "todos": project_todos,
        }

        # The overview displays time blocks for today and tomorrow only.
        if compact:
            raw_agenda = workspace_agenda.build(username, today, today + timedelta(days=1), semester_start, [])
        else:
            raw_agenda = _workspace_agenda(username, today, today + timedelta(days=13))
        agenda = {"ok": True, **raw_agenda}
        extra = {}
        if include_changes:
            try:
                extra["academic_changes"] = academic_changes.summary(username)
            except (JsonFileCorruptionError, agent_ledger.LedgerWriteError, OSError):
                current_app.logger.exception("Academic change summary unavailable")
        if not compact:
            projects.update(tracks=track_views, last_viewed_project_id=project_state["last_viewed_project_id"])
            agenda["sync_status"] = sync_platforms
            extra = {
                "recurring_todos": [_enrich_recurring_series(s, tags_by_id) for s in recurring_store["series"] if not s.get("deleted_at")],
                "schedule_today": _legacy_schedule_today(raw_agenda),
            }

        # 6 Platforms + unified sync credibility (pure pass over the single platform_sync.load read)
        platforms, credibility, refresh_check = _build_platforms(
            username,
            now_cst=now_cst,
            retention_days=retention_days,
            sync_platforms=sync_platforms,
            subtask_records=subtask_records,
            dashboard_app=dashboard_app,
        )
        if compact:
            for result in platforms.values():
                result.pop("items", None)  # The browser uses the resolved rows in data.
        reauth_platforms = list(credibility["reauth_platforms"])

        rest_payload = {
            "ok": True,
            "today_shanghai": today_iso,
            "term": term,
            "weather": weather,
            "preferences": preferences,
            "tags": tags,
            "custom_todos": custom_todos,
            "projects": projects,
            "agenda": agenda,
            "platforms": platforms,
            "reauth_platforms": reauth_platforms,
            "sync_credibility": credibility,
            "refresh_check": refresh_check,
            **extra,
        }
    rest_bytes = json.dumps(rest_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")[1:]
    _cache_put(cache_key, rest_bytes)
    return Response(
        b'{"clock":' + clock_bytes + b"," + rest_bytes,
        status=200,
        mimetype="application/json",
        headers={"ETag": etag},
    )
