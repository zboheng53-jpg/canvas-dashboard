"""Fetch Canvas assignments from iCal calendar feed.

The calendar feed URL includes an authentication token so no browser
login is needed.  The feed is standard iCal format (RFC 5545).
"""
from collections.abc import Mapping
import logging
from datetime import datetime, timezone, timedelta

import hashlib
import ipaddress
import time
import requests
import socket
import settings
import auth
import sync_credibility
from icalendar import Calendar
from urllib.parse import urlsplit

from credential_vault import SchemaAnomalyError
from platform_state import PlatformStateStore, state_to_retention_map
from platforms.base import merge_platform_items_with_retention
from storage import locked_json_update, read_json_file, write_json_file
from sync_credibility import SyncOutcome, SyncScope
from time_semantics import SHANGHAI_TZ, now_shanghai, parse_due
from user_paths import user_dir

logger = logging.getLogger(__name__)

CST = SHANGHAI_TZ
_state_store = PlatformStateStore(lambda username: user_dir(username) / "canvas_state.json", str, cache_filename="canvas_cache.json")
_CANVAS_FEED_SCOPE = SyncScope(id="feed", name="Canvas 日历馈送").to_dict()


def _canvas_unconfirmed_scope(reason: str | None = None, error_code: str | None = None) -> dict:
    return SyncScope(
        id="feed",
        name="Canvas 日历馈送",
        status="unconfirmed",
        reason=reason,
        error_code=error_code,
    ).to_dict()


def get_feed_url(username):
    config_file = user_dir(username) / "config.json"
    return read_json_file(config_file, {}).get("calendar_feed_url")


def validate_feed_url(url: str) -> tuple[bool, str | None]:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (ValueError, TypeError):
        return False, "日历链接格式无效"
    if parsed.scheme != "https":
        return False, "calendar feed URL must use HTTPS"
    if not parsed.hostname or parsed.username or parsed.password:
        return False, "calendar feed URL must use a public hostname"
    try:
        addresses = socket.getaddrinfo(parsed.hostname, None, type=socket.SOCK_STREAM)
        resolved = {record[4][0] for record in addresses}
    except socket.gaierror:
        return False, "calendar feed hostname could not be resolved"
    if not resolved or any(not ipaddress.ip_address(address).is_global for address in resolved):
        return False, "calendar feed URL must resolve to public addresses"
    if parsed.hostname.lower() not in settings.CANVAS_FEED_HOSTS or port not in (None, 443):
        return False, "请使用受支持的 Canvas 日历链接；其他学校需由维护者配置域名"
    return True, None


def save_feed_url(username, url):
    ok, error = validate_feed_url(url)
    if not ok:
        return False, error
    config_file = user_dir(username) / "config.json"
    def update(config):
        config["calendar_feed_url"] = url
        config["canvas_connection_revision"] = int(config.get("canvas_connection_revision", 0)) + 1
        return config
    with auth.account_operation(username):
        locked_json_update(config_file, {}, update)
    return True, None


def has_feed_url(username):
    return bool(get_feed_url(username))


def remove_feed_url(username):
    config_file = user_dir(username) / "config.json"
    def remove(config):
        config.pop("calendar_feed_url", None)
        config["canvas_connection_revision"] = int(config.get("canvas_connection_revision", 0)) + 1
        return config
    with auth.account_operation(username):
        locked_json_update(config_file, {}, remove)


def _connection_revision(username):
    return read_json_file(user_dir(username) / "config.json", {}).get("canvas_connection_revision", 0)


def _extract_stable_id(url, uid):
    """Extract Canvas assignment/event stable string ID from URL fragment or path or UID."""
    if url:
        if "#" in url:
            fragment = url.rsplit("#", 1)[1]
            for prefix, type_name in (("assignment_", "assignment"), ("calendar_event_", "calendar_event")):
                if fragment.startswith(prefix):
                    obj_id = fragment[len(prefix):]
                    if obj_id.isdigit():
                        return f"canvas:{type_name}:{obj_id}"
        for pattern, type_name in (("/assignments/", "assignment"), ("/calendar_events/", "calendar_event")):
            if pattern in url:
                part = url.split(pattern, 1)[1].split("?")[0].split("#")[0].strip("/")
                if part and part.isdigit():
                    return f"canvas:{type_name}:{part}"
    clean_uid = uid or ""
    uid_hash = hashlib.sha256(clean_uid.encode("utf-8")).hexdigest()
    return f"canvas:event:{uid_hash}"


def _migrate_state_from_cache(username, fresh_items=None):
    """Migrate old IDs in state and subtasks to stable typed assignment/event IDs.

    Serializes under `auth.account_operation(username)` and updates each file
    sequentially without nested per-file locks.
    """
    u_dir = user_dir(username)
    state_file = u_dir / "canvas_state.json"
    cache_file = u_dir / "canvas_cache.json"
    subtasks_file = u_dir / "external_subtasks.json"
    aliases_file = u_dir / "canvas_id_migration.json"
    schedules_file = u_dir / "schedule_items.json"

    if not cache_file.exists():
        return []
    snapshot = read_json_file(cache_file, [])
    if all(str(item.get("id")).startswith("canvas:") for item in snapshot) and (
        not fresh_items or not any(str(item.get("id")).startswith("canvas:legacy:") for item in snapshot)
    ):
        return snapshot

    fresh_by_legacy = {}
    for item in fresh_items or []:
        uid = item.get("uid")
        if uid:
            old_hash = str(int(hashlib.sha256(uid.encode("utf-8")).hexdigest(), 16) % 1000000)
            fresh_by_legacy.setdefault(old_hash, set()).add(str(item["id"]))

    lock_root = u_dir.parent.parent if u_dir.parent.name == "users" else None
    with auth.account_operation(username, data_dir=lock_root):
        if not cache_file.exists():
            return []
        cache_items = read_json_file(cache_file, [])
        candidates = {}
        replacements = []
        for item in cache_items:
            old_id = str(item.get("id"))
            new_id = old_id
            if old_id.startswith("canvas:legacy:"):
                options = fresh_by_legacy.get(old_id.removeprefix("canvas:legacy:"), set())
                if len(options) == 1:
                    new_id = next(iter(options))
            elif not old_id.startswith("canvas:"):
                url, uid = item.get("url", ""), item.get("uid")
                extracted = _extract_stable_id(url, uid or old_id)
                if not extracted.startswith("canvas:event:") or uid:
                    new_id = extracted
                else:
                    options = fresh_by_legacy.get(old_id, set())
                    new_id = next(iter(options)) if len(options) == 1 else f"canvas:legacy:{old_id}"
            candidates.setdefault(old_id, set()).add(new_id)
            replacements.append({**item, "id": new_id})
        mapping = {key: next(iter(values)) for key, values in candidates.items() if len(values) == 1 and key != next(iter(values))}
        ambiguous = {key: sorted(values) for key, values in candidates.items() if len(values) > 1}
        if not mapping and not ambiguous:
            return cache_items

        # Sequential per-file updates under account_operation (no nested file locks).
        def save_aliases(data):
            data.setdefault("aliases", {}).update(mapping)
            data.setdefault("ambiguous", {}).update(ambiguous)
            for key in ambiguous:
                data["aliases"].pop(key, None)
            return data

        migration = locked_json_update(aliases_file, {}, save_aliases)

        def mapped(value):
            value = str(value)
            seen = set()
            while value in migration["aliases"] and value not in seen:
                seen.add(value)
                value = migration["aliases"][value]
            return value

        if state_file.exists():
            def migrate_state(state):
                for key in ("hidden", "highlighted", "deleted", "completed", "reopened",
                            "completed_archived", "expired_deleted"):
                    if key in state:
                        state[key] = list(dict.fromkeys(mapped(value) for value in state[key]))
                for field in ("overrides", "notes", "tracking", "completed_at", "completed_items"):
                    if field not in state:
                        continue
                    records = dict(state[field])
                    for key, record in state[field].items():
                        target = mapped(key)
                        if target == key:
                            continue
                        if field == "overrides":
                            records[target] = {**record, **records.get(target, {})}
                        elif field == "completed_items":
                            records.setdefault(target, {**record, "id": target})
                        else:
                            records.setdefault(target, record)
                        records.pop(key, None)
                    state[field] = records
                return state

            locked_json_update(state_file, {}, migrate_state)

        if subtasks_file.exists():
            def migrate_subtasks(records):
                for key, value in list(records.items()):
                    if key.startswith("canvas:"):
                        target = "canvas:" + mapped(key[len("canvas:"):])
                        if target != key and target not in records:
                            records[target] = value
                            records.pop(key)
                return records

            locked_json_update(subtasks_file, {}, migrate_subtasks)

        if schedules_file.exists():
            def migrate_schedule_refs(records):
                for kind in ("recurring", "one_off"):
                    for item in records.get(kind, []):
                        ref = item.get("action_ref")
                        if ref and ref.startswith("canvas:"):
                            item["action_ref"] = "canvas:" + mapped(ref[len("canvas:"):])
                return records

            locked_json_update(schedules_file, {}, migrate_schedule_refs)

        # Write cache last so any interrupted migration retries steps 1-4 idempotently.
        locked_json_update(cache_file, [], lambda _existing: replacements)
        return replacements


def load_item_aliases(username):
    return read_json_file(user_dir(username) / "canvas_id_migration.json", {}).get("aliases", {})


def resolve_item_id(username, item_id, *, aliases=None):
    if aliases is None:
        aliases = load_item_aliases(username)
    value, seen = str(item_id), set()
    while value in aliases and value not in seen:
        seen.add(value)
        value = aliases[value]
    return value


def cached_items(username):
    return _migrate_state_from_cache(username)


def load_state(username):
    """Load hidden/highlighted Canvas item IDs."""
    _migrate_state_from_cache(username)
    return _state_store.load(username)


def save_state(username, state):
    _state_store.save(username, state)


def delete_expired_hidden(username, expired_ids):
    return _state_store.delete_expired_hidden(username, expired_ids)




def update_state(username, action, item_id):
    """Apply a state action: hide, unhide, highlight, unhighlight."""
    _migrate_state_from_cache(username)
    return _state_store.update(username, action, resolve_item_id(username, item_id))


def update_override(username, item_id, patch=None, restore=False):
    _migrate_state_from_cache(username)
    return _state_store.update_override(username, resolve_item_id(username, item_id), patch, restore)


def _merge_canvas_items_with_retention(username: str, fresh_items: list[dict], *, return_report: bool = False):
    cache_file = user_dir(username) / "canvas_cache.json"
    existing_items = read_json_file(cache_file, []) if cache_file.exists() else []
    if not isinstance(existing_items, list):
        existing_items = []
    local_states = state_to_retention_map(_state_store.load(username))
    merged, report = merge_platform_items_with_retention(
        existing_items,
        fresh_items,
        local_states,
        now_shanghai(),
        return_report=True,
    )
    merged.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))
    if return_report:
        return merged, report
    return merged


def _validate_ical_response(resp) -> None:
    headers = getattr(resp, "headers", None)
    content_type = headers.get("Content-Type") if isinstance(headers, Mapping) else None
    raw_text = getattr(resp, "text", None)
    anomaly = sync_credibility.classify_http_200_anomaly(
        raw_text,
        expected_kind="ical",
        content_type=content_type,
    )
    if anomaly is not None:
        raise SchemaAnomalyError(
            anomaly.message,
            code=anomaly.anomaly_code,
            anomaly_code=anomaly.anomaly_code,
            detail=anomaly.detail,
        )


def _resolve_canvas_attempt(attempt_seq: int | None, attempt_started_at: str | None) -> tuple[int, str]:
    import http_sync
    import platform_sync

    if attempt_seq is not None:
        if attempt_started_at is not None:
            return int(attempt_seq), attempt_started_at
        _, fallback_started = platform_sync.begin_sync_attempt()
        return int(attempt_seq), fallback_started
    active = http_sync.current_sync_attempt()
    if active is not None:
        return int(active[0]), active[1]
    return platform_sync.begin_sync_attempt()


def _fetch_and_commit_canvas(
    username: str,
    *,
    initial_identity=None,
    revision: int | None = None,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
    background: bool = False,
):
    import http_sync
    import platform_sync

    u_dir = user_dir(username)
    cache_file = u_dir / "canvas_cache.json"
    if initial_identity is None:
        initial_identity = http_sync.get_account_identity(username)
    if background and initial_identity is None:
        return None
    if revision is None:
        revision = _connection_revision(username)
    seq, started_at = _resolve_canvas_attempt(attempt_seq, attempt_started_at)

    feed_url = get_feed_url(username)
    if not feed_url:
        if background:
            return None
        return {"ok": False, "error": "请先设置日历馈送源 URL", "data": [], "need_setup": True}

    auth_ident = auth.session_identity(username)
    expected_identity = initial_identity if (initial_identity is not None and initial_identity == auth_ident) else None

    def _revision_check() -> bool:
        if initial_identity is not None and http_sync.get_account_identity(username) != initial_identity:
            return False
        return has_feed_url(username) and _connection_revision(username) == revision

    def _commit(outcome: SyncOutcome, write_cache_fn=None) -> dict:
        return platform_sync.commit_sync_writeback(
            username,
            "canvas",
            attempt_seq=seq,
            attempt_started_at=started_at,
            outcome=outcome,
            write_cache_fn=write_cache_fn,
            expected_identity=expected_identity,
            revision_check=_revision_check,
            base_dir=u_dir,
        )

    valid, error = validate_feed_url(feed_url)
    if not valid:
        err_msg = error or "Canvas 日历链接无效"
        outcome = SyncOutcome(
            platform="canvas",
            sync_state="transient_failure",
            has_cache=cache_file.exists(),
            scope_kind="feed",
            directory_confirmed=False,
            expected_scope_count=None,
            unconfirmed_scopes=[_canvas_unconfirmed_scope(err_msg, "invalid_feed_url")],
            error_code="invalid_feed_url",
            error_message=err_msg,
        )
        commit_res = _commit(outcome)
        if background:
            if not commit_res["committed"]:
                return {"ok": False, "committed": False, "reason": commit_res["reason"]}
            return {"ok": False, "sync_state": "transient_failure", "code": "invalid_feed_url"}
        result = _fallback_cache(username)
        result.update(error=err_msg, refresh_failed=True)
        return result

    try:
        # Feed URLs contain a secret. Do not forward it through redirects or
        # allow an arbitrary registered account to target internal services.
        resp = requests.get(feed_url, timeout=30, allow_redirects=False)
        if resp.status_code in (401, 403):
            logger.warning("Calendar feed returned %s", resp.status_code)
            err_msg = "Canvas 日历链接已失效或无权限，请重新配置"
            outcome = SyncOutcome(
                platform="canvas",
                sync_state="auth_expired",
                has_cache=cache_file.exists(),
                scope_kind="feed",
                directory_confirmed=False,
                expected_scope_count=None,
                unconfirmed_scopes=[_canvas_unconfirmed_scope(err_msg, "needs_reauth")],
                error_code="needs_reauth",
                error_message=err_msg,
                needs_reauth=True,
            )
            commit_res = _commit(outcome)
            if background:
                if not commit_res["committed"]:
                    return {"ok": False, "committed": False, "reason": commit_res["reason"]}
                return {
                    "ok": False,
                    "code": "needs_reauth",
                    "needs_reauth": True,
                    "sync_state": "auth_expired",
                }
            fallback = _fallback_cache(username)
            fallback.update(
                code="needs_reauth",
                needs_reauth=True,
                sync_state="auth_expired",
                error=err_msg,
            )
            return fallback

        if resp.status_code != 200:
            logger.warning("Calendar feed returned %s", resp.status_code)
            err_code = f"http_{resp.status_code}"
            err_msg = "Canvas 刷新失败，已保留上次数据"
            outcome = SyncOutcome(
                platform="canvas",
                sync_state="transient_failure",
                has_cache=cache_file.exists(),
                scope_kind="feed",
                directory_confirmed=False,
                expected_scope_count=None,
                unconfirmed_scopes=[_canvas_unconfirmed_scope(err_msg, err_code)],
                error_code=err_code,
                error_message=err_msg,
            )
            commit_res = _commit(outcome)
            if background:
                if not commit_res["committed"]:
                    return {"ok": False, "committed": False, "reason": commit_res["reason"]}
                return {"ok": False, "sync_state": "transient_failure", "code": err_code}
            return _fallback_cache(username)

        if _parse_ical is _ORIG_PARSE_ICAL:
            _validate_ical_response(resp)
        items = _parse_ical(resp.text)

        sync_state = "complete_success" if items else "complete_empty"
        outcome = SyncOutcome(
            platform="canvas",
            sync_state=sync_state,
            has_cache=True,
            scope_kind="feed",
            directory_confirmed=True,
            expected_scope_count=1,
            confirmed_scopes=[_CANVAS_FEED_SCOPE],
        )
        merged_holder: dict = {}

        def _write_cache():
            _migrate_state_from_cache(username, items)
            merged, report = _merge_canvas_items_with_retention(username, items, return_report=True)
            write_json_file(cache_file, merged)
            outcome.item_counts = report.to_dict()
            merged_holder["merged"] = merged
            merged_holder["report"] = report
            return merged

        commit_res = _commit(outcome, write_cache_fn=_write_cache)
        if not commit_res["committed"]:
            if background:
                return {"ok": False, "committed": False, "reason": commit_res["reason"]}
            return {
                "ok": False,
                "committed": False,
                "reason": commit_res["reason"],
                "data": [],
                "cached": True,
            }
        if background:
            return {"ok": True, "committed": True, "sync_state": outcome.sync_state}
        return {
            "ok": True,
            "data": merged_holder["merged"],
            "cached": False,
            "sync_state": outcome.sync_state,
        }

    except SchemaAnomalyError as exc:
        logger.warning("Calendar feed schema anomaly (%s)", exc.anomaly_code)
        err_msg = str(exc) or "Canvas 日历馈送格式异常，已保留上次数据"
        outcome = SyncOutcome(
            platform="canvas",
            sync_state="schema_anomaly",
            has_cache=cache_file.exists(),
            scope_kind="feed",
            directory_confirmed=False,
            expected_scope_count=None,
            unconfirmed_scopes=[_canvas_unconfirmed_scope(err_msg, exc.anomaly_code)],
            error_code=exc.anomaly_code,
            error_message=err_msg,
            anomaly_code=exc.anomaly_code,
            anomaly_message=err_msg,
        )
        commit_res = _commit(outcome)
        if background:
            if not commit_res["committed"]:
                return {"ok": False, "committed": False, "reason": commit_res["reason"]}
            return {
                "ok": False,
                "code": exc.anomaly_code,
                "sync_state": "schema_anomaly",
                "error": err_msg,
            }
        fallback = _fallback_cache(username)
        fallback.update(
            code=exc.anomaly_code,
            sync_state="schema_anomaly",
            schema_anomaly=True,
            error=err_msg,
        )
        return fallback
    except requests.RequestException as exc:
        logger.warning("Calendar feed request failed (%s)", type(exc).__name__)
        err_code = "upstream_timeout" if isinstance(exc, requests.Timeout) else type(exc).__name__
        err_msg = "Canvas 刷新失败，已保留上次数据"
        outcome = SyncOutcome(
            platform="canvas",
            sync_state="transient_failure",
            has_cache=cache_file.exists(),
            scope_kind="feed",
            directory_confirmed=False,
            expected_scope_count=None,
            unconfirmed_scopes=[_canvas_unconfirmed_scope(err_msg, err_code)],
            error_code=err_code,
            error_message=err_msg,
        )
        commit_res = _commit(outcome)
        if background:
            if not commit_res["committed"]:
                return {"ok": False, "committed": False, "reason": commit_res["reason"]}
            return {"ok": False, "sync_state": "transient_failure", "code": err_code}
        return _fallback_cache(username)
    except Exception as exc:
        logger.error("Calendar feed parse error (%s)", type(exc).__name__)
        err_code = type(exc).__name__
        err_msg = "Canvas 刷新失败，已保留上次数据"
        outcome = SyncOutcome(
            platform="canvas",
            sync_state="transient_failure",
            has_cache=cache_file.exists(),
            scope_kind="feed",
            directory_confirmed=False,
            expected_scope_count=None,
            unconfirmed_scopes=[_canvas_unconfirmed_scope(err_msg, err_code)],
            error_code=err_code,
            error_message=err_msg,
        )
        commit_res = _commit(outcome)
        if background:
            if not commit_res["committed"]:
                return {"ok": False, "committed": False, "reason": commit_res["reason"]}
            return {"ok": False, "sync_state": "transient_failure", "code": err_code}
        return _fallback_cache(username)


def fetch_canvas_planner(username, *, attempt_seq=None, attempt_started_at=None):
    """Fetch incomplete planner items from the Canvas iCal feed."""
    return _fetch_and_commit_canvas(
        username,
        attempt_seq=attempt_seq,
        attempt_started_at=attempt_started_at,
        background=False,
    )



def _parse_ical(raw):
    """Parse iCal string and return list of todo dicts (excluding past items)."""
    anomaly = sync_credibility.classify_http_200_anomaly(raw, expected_kind="ical")
    if anomaly is not None:
        raise SchemaAnomalyError(
            anomaly.message,
            code=anomaly.anomaly_code,
            anomaly_code=anomaly.anomaly_code,
            detail=anomaly.detail,
        )
    results = []
    try:
        cal = Calendar.from_ical(raw)
    except Exception as exc:
        raise SchemaAnomalyError(
            "Canvas 日历馈送解析异常，已保留上次数据",
            code="invalid_ical_payload",
            anomaly_code="invalid_ical_payload",
            detail=str(exc),
        ) from exc
    cutoff = now_shanghai().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=30)

    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        summary = str(component.get("summary", "无标题"))
        description = str(component.get("description", ""))
        url = str(component.get("url", ""))
        uid = str(component.get("uid", summary))

        # Parse due date from DTSTART or DTEND
        due_spec = None
        for attr in ("dtstart", "dtend"):
            raw_dt = component.get(attr)
            if raw_dt:
                dt_val = raw_dt.dt
                if isinstance(dt_val, datetime):
                    if dt_val.tzinfo is None:
                        dt_val = dt_val.replace(tzinfo=timezone.utc)
                    due_spec = parse_due(dt_val)
                else:
                    # Pure date stays date_only (YYYY-MM-DD), never converted to 00:00:00+08:00
                    due_spec = parse_due(dt_val, kind_hint="date_only")
                break

        # Extract course name from description (Canvas format)
        course = ""
        if description:
            for line in description.split("\n"):
                line = line.strip()
                for prefix in ("课程:", "Course:", "课程名称:"):
                    if line.startswith(prefix):
                        course = line.split(":", 1)[1].strip()
                        break
                if course:
                    break

        if due_spec is None or due_spec.kind == "none" or due_spec.effective_dt is None:
            continue  # no due date
        if due_spec.effective_dt < cutoff:
            continue  # expired beyond 30-day retention window

        if due_spec.kind == "date_only":
            due_str = due_spec.due_display
            due_ts_value = due_spec.due_display
            due_date_only = True
        else:
            due_str = due_spec.due_display
            due_ts_value = (due_spec.original_dt or due_spec.effective_dt).isoformat()
            due_date_only = False

        results.append({
            "id": _extract_stable_id(url, uid),
            "uid": uid,
            "title": summary,
            "course": course,
            "due_str": due_str,
            "due_ts": due_ts_value,
            "due_date_only": due_date_only,
            "type": "作业",
            "type_raw": "assignment",
            "item_type": "assignment",
            "remote_status": "unknown",
            "url": url,
        })

    results.sort(key=lambda x: (0 if x["due_ts"] else 1, x["due_ts"] or ""))
    return results


_ORIG_PARSE_ICAL = _parse_ical


def _to_cst_datetime(dt):
    """Convert various datetime types to CST-aware datetime or None."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CST)
    # date only
    d = datetime.combine(dt, datetime.min.time())
    return d.replace(tzinfo=CST)


def _fallback_cache(username):
    cache_file = user_dir(username) / "canvas_cache.json"
    if cache_file.exists():
        items = cached_items(username)
        migration = read_json_file(user_dir(username) / "canvas_id_migration.json", {})
        result = {"ok": True, "data": items, "cached": True}
        if migration.get("ambiguous"):
            result["migration_ambiguous_ids"] = sorted(migration["ambiguous"])
        return result
    return {"ok": False, "error": "无法获取日历数据，且无缓存数据", "data": []}


CANVAS_CACHE_TTL_SECONDS = 30 * 60


def get_cached_todos(username: str, now: float | None = None) -> dict:
    """Return cached Canvas items with staleness indication."""
    cache_file = user_dir(username) / "canvas_cache.json"
    if not cache_file.exists():
        return {
            "ok": False,
            "data": [],
            "cached": True,
            "has_cache": False,
            "stale": True,
            "fetched_at": None,
        }
    try:
        items = cached_items(username)
        mtime = cache_file.stat().st_mtime
    except OSError:
        return {
            "ok": False,
            "data": [],
            "cached": True,
            "has_cache": False,
            "stale": True,
            "fetched_at": None,
        }
    now = now or time.time()
    stale = (now - mtime) > CANVAS_CACHE_TTL_SECONDS
    return {
        "ok": True,
        "data": items,
        "cached": True,
        "has_cache": True,
        "fetched_at": mtime,
        "stale": stale,
    }


def _run_background_refresh(
    username: str,
    initial_identity=None,
    revision=None,
    *,
    attempt_seq=None,
    attempt_started_at=None,
):
    return _fetch_and_commit_canvas(
        username,
        initial_identity=initial_identity,
        revision=revision,
        attempt_seq=attempt_seq,
        attempt_started_at=attempt_started_at,
        background=True,
    )


def start_background_refresh(username: str, *, retry_reauth=False) -> bool:
    """Submit background Canvas refresh to unified bounded executor."""
    if not has_feed_url(username):
        return False
    import http_sync
    import platform_sync

    with auth.account_operation(username):
        identity = http_sync.get_account_identity(username)
        revision = _connection_revision(username)
    attempt_seq, attempt_started_at = platform_sync.begin_sync_attempt()
    return http_sync.submit_http_sync(
        username,
        "canvas",
        lambda: _run_background_refresh(username, identity, revision),
        is_connected_fn=has_feed_url,
        write_check=lambda: _connection_revision(username) == revision,
        retry_reauth=retry_reauth,
        attempt_seq=attempt_seq,
        attempt_started_at=attempt_started_at,
    )


def is_refreshing(username: str) -> bool:
    """Check if Canvas sync is currently active for user."""
    import http_sync
    return http_sync.is_refreshing(username, "canvas")
