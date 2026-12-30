"""Pre-launch capacity guard: the emergency brake for new registrations.

The small-group deployment runs one Web process with a bounded thread pool and
process-local file locks. Adding accounts adds background platform refreshes,
browser sessions and slow upstream calls, so *parallel* work, not the account
count alone, is what can take the server down.

This module watches three admission thresholds and closes **new registrations**
as soon as one of them is reached. Existing accounts keep working; the public
register page explains the pause instead of offering a form that would fail,
and `/api/auth/register` rejects with the same reason so the UI cannot be
bypassed by calling the API directly.

Metrics are aggregates only and never contain usernames. An unreadable metric
file is reported fail-closed: the guard keeps registrations closed instead of
assuming there is room left.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import auth
import login_capacity
import settings
import user_paths
from storage import locked_json_update, read_json_file

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))

PRESENCE_FILE = ".capacity_presence.json"
STATE_FILE = ".capacity_guard_state.json"

REASON_MANUAL = "manual_pause"
REASON_TOTAL_USERS = "capacity_total_users"
REASON_ACTIVE_USERS = "capacity_active_users"
REASON_CONNECTED_PLATFORMS = "capacity_connected_platforms"
REASON_CHECK_FAILED = "capacity_check_failed"

# Admission gates in reporting order, as (reason code, metric field).
_GATES = (
    (REASON_TOTAL_USERS, "total_users"),
    (REASON_ACTIVE_USERS, "active_users"),
    (REASON_CONNECTED_PLATFORMS, "connected_platforms"),
)
_CAPACITY_REASONS = frozenset(
    {REASON_TOTAL_USERS, REASON_ACTIVE_USERS, REASON_CONNECTED_PLATFORMS}
)

_CACHE_TTL_SECONDS = 2.0
_LOGIN_SLOTS_TTL_SECONDS = 5.0
_PLATFORM_FULL_RESCAN_INTERVAL_SECONDS = 30.0
_TOUCH_MIN_INTERVAL_SECONDS = 60 * 60
_PRESENCE_RETENTION_DAYS = 90
_MAX_CACHED_ROOTS = 16

_cache_lock = threading.Lock()
_cache = {"key": None, "at": 0.0, "value": None}
_mutation_seq = 0
_index_lock = threading.Lock()
# root_key -> {"users_dir_mtime_ns": int | None, "per_user": dict[str, int], "total": int,
#              "dirty_users": set[str], "last_full_scan_at": float}
_platform_index: dict[str, dict] = {}
# root_key -> {"sig": tuple | None, "seen": dict}
_presence_cache: dict[str, dict] = {}
# root_key -> {"sig": tuple, "total_users": int, "active_timestamps": list[datetime]}
_users_activity_cache: dict[str, dict] = {}
# root_key -> {"at": float, "max_sessions": int, "value": dict}
_login_slots_cache: dict[str, dict] = {}
_touch_lock = threading.Lock()
_last_touch: dict[tuple[str, str], float] = {}
_latch_lock = threading.Lock()
_last_latch: dict[str, tuple] = {}


def _root_key(root: Path) -> str:
    return os.path.normcase(os.path.abspath(root))


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _count_connected_in_data(data) -> int:
    platforms = data.get("platforms", {}) if isinstance(data, dict) else {}
    if not isinstance(platforms, dict):
        return 0
    return sum(
        1
        for value in platforms.values()
        if isinstance(value, dict) and value.get("connection_state") == "connected"
    )


def _bump_mutation_seq() -> None:
    global _mutation_seq
    with _cache_lock:
        _mutation_seq += 1


def notify_users_changed(root: Path | None = None) -> None:
    """Called when users.json is written or deleted."""
    if root is not None:
        key = _root_key(root)
        with _index_lock:
            _users_activity_cache.pop(key, None)
    else:
        with _index_lock:
            _users_activity_cache.clear()
    _bump_mutation_seq()


def notify_presence_changed(root: Path | None = None) -> None:
    """Called when .capacity_presence.json is written or deleted."""
    if root is not None:
        key = _root_key(root)
        with _index_lock:
            _presence_cache.pop(key, None)
            _users_activity_cache.pop(key, None)
    else:
        with _index_lock:
            _presence_cache.clear()
            _users_activity_cache.clear()
    _bump_mutation_seq()


def notify_user_changed(root: Path, username: str) -> None:
    """Called when a user directory is added, removed, or isolated."""
    key = _root_key(root)
    with _index_lock:
        entry = _platform_index.get(key)
        if entry is not None:
            entry["dirty_users"].add(username)
            entry["users_dir_mtime_ns"] = None
        _users_activity_cache.pop(key, None)
        _login_slots_cache.pop(key, None)
    _bump_mutation_seq()


def notify_platform_status_changed(path: Path, *, data=None, deleted: bool = False) -> None:
    """Incrementally update connected platform count when platform_sync_status.json changes."""
    path = Path(path)
    # Expected layout: <root>/users/<username>/platform_sync_status.json
    try:
        user_folder = path.parent
        users_dir = user_folder.parent
        if users_dir.name != "users":
            return
        root = users_dir.parent
        username = user_folder.name
    except Exception:
        return
    key = _root_key(root)
    with _index_lock:
        entry = _platform_index.get(key)
        if entry is not None:
            if deleted:
                old = entry["per_user"].pop(username, 0)
                entry["total"] = max(0, entry["total"] - old)
                entry["dirty_users"].discard(username)
            elif data is not None:
                new_count = _count_connected_in_data(data)
                old = entry["per_user"].get(username, 0)
                entry["per_user"][username] = new_count
                entry["total"] = max(0, entry["total"] + (new_count - old))
                entry["dirty_users"].discard(username)
            else:
                entry["dirty_users"].add(username)
    _bump_mutation_seq()


def notify_login_slots_changed(path: Path | None = None) -> None:
    """Invalidate cached informational login_slots snapshot."""
    with _index_lock:
        if path is None:
            _login_slots_cache.clear()
        else:
            p = Path(path)
            if p.parent.parent.name == "users":
                _login_slots_cache.pop(_root_key(p.parent.parent.parent), None)
            else:
                _login_slots_cache.pop(_root_key(p.parent), None)


@dataclass(frozen=True)
class CapacityDecision:
    """One admission decision plus the aggregate evidence behind it."""

    registration_open: bool
    reason: str | None
    reasons: tuple[str, ...]
    metrics: dict | None
    thresholds: dict
    manual_pause: bool
    checked_at: str

    def as_dict(self) -> dict:
        return {
            "registration_open": self.registration_open,
            "reason": self.reason,
            "reasons": list(self.reasons),
            "manual_pause": self.manual_pause,
            "metrics": self.metrics,
            "thresholds": self.thresholds,
            "checked_at": self.checked_at,
        }


_CAPACITY_COPY = {
    "title": "注册暂时关闭",
    "badge": "容量已满",
    "paragraphs": (
        "感谢你关注 Canvas Dashboard。由于服务器并行处理能力有限，本站已经达到本轮小范围开放的用户上限，因此暂时停止新注册。",
        "我们正在处理扩容与并发隔离，解决后会继续开放注册；开放时间会在本页和更新日志中说明。",
    ),
    "note": "已有账号不受影响，可以正常登录并继续使用。",
    "thanks": "谢谢你的期待与谅解。",
    "summary": "服务器并行能力已达本轮开放的用户上限，暂时停止新注册；已有账号仍可正常登录。",
}

_MANUAL_COPY = {
    "title": "注册暂时关闭",
    "badge": "维护中",
    "paragraphs": (
        "站点正在维护，暂时停止新注册。",
        "维护结束后会重新开放注册；具体时间请留意本页提示或联系站点维护者。",
    ),
    "note": "已有账号不受影响，仍可正常登录。",
    "thanks": "谢谢你的理解。",
    "summary": "暂时停止新账户注册，已有账户仍可登录。",
}

_CHECK_COPY = {
    "title": "注册暂时关闭",
    "badge": "保护中",
    "paragraphs": (
        "本站暂时停止新注册。容量状态正在核对，为避免服务器过载，在确认可用容量前不会开放注册。",
        "核对完成后会恢复注册。",
    ),
    "note": "已有账号不受影响，可以正常登录并继续使用。",
    "thanks": "谢谢你的耐心与谅解。",
    "summary": "容量状态暂时无法确认，为保护服务器已暂停新注册；已有账号仍可正常登录。",
}


def data_root() -> Path:
    """Resolve the active data root per call so tests and previews can redirect it."""
    return Path(user_paths.DATA_DIR)


def _now() -> datetime:
    return datetime.now(CST)


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CST)
    return parsed


def thresholds() -> dict:
    return {
        "total_users": settings.CAPACITY_MAX_TOTAL_USERS,
        "active_users": settings.CAPACITY_MAX_ACTIVE_USERS,
        "connected_platforms": settings.CAPACITY_MAX_CONNECTED_PLATFORMS,
    }


def _presence(root: Path) -> tuple[tuple[int, int, int] | None, dict]:
    path = root / PRESENCE_FILE
    sig = _stat_sig(path)
    key = _root_key(root)
    if sig is None:
        with _index_lock:
            _presence_cache.pop(key, None)
        return None, {}
    with _index_lock:
        cached = _presence_cache.get(key)
        if cached is not None and cached["sig"] == sig:
            return sig, cached["seen"]
    data = read_json_file(path, {})
    seen = data.get("seen", {}) if isinstance(data, dict) else {}
    seen = seen if isinstance(seen, dict) else {}
    with _index_lock:
        if len(_presence_cache) >= _MAX_CACHED_ROOTS and key not in _presence_cache:
            _presence_cache.clear()
        _presence_cache[key] = {"sig": sig, "seen": seen}
    return sig, seen


def _latest_activity(record: dict, seen_at) -> datetime | None:
    known = [
        parsed
        for parsed in (_parse_time(record.get("last_login_at")), _parse_time(seen_at))
        if parsed is not None
    ]
    return max(known) if known else None


def _read_user_connected_count(users_dir: Path, username: str) -> int:
    status_path = users_dir / username / "platform_sync_status.json"
    if not status_path.exists():
        return 0
    data = read_json_file(status_path, {})
    return _count_connected_in_data(data)


def _full_scan_connected_platforms(users_dir: Path) -> tuple[int | None, dict[str, int], int]:
    try:
        dir_mtime_ns = os.stat(users_dir).st_mtime_ns
    except OSError:
        return None, {}, 0
    per_user: dict[str, int] = {}
    total = 0
    with os.scandir(users_dir) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            status_path = Path(entry.path) / "platform_sync_status.json"
            if not status_path.exists():
                per_user[entry.name] = 0
                continue
            count = _count_connected_in_data(read_json_file(status_path, {}))
            per_user[entry.name] = count
            total += count
    return dir_mtime_ns, per_user, total


def _connected_platforms(root: Path) -> int:
    users_dir = root / "users"
    key = _root_key(root)
    try:
        dir_st = os.stat(users_dir)
    except OSError:
        with _index_lock:
            _platform_index.pop(key, None)
        return 0
    dir_mtime_ns = dir_st.st_mtime_ns
    now_mono = time.monotonic()

    with _index_lock:
        cached = _platform_index.get(key)
        if cached is not None:
            needs_full = (now_mono - cached["last_full_scan_at"]) >= _PLATFORM_FULL_RESCAN_INTERVAL_SECONDS
            dir_changed = cached["users_dir_mtime_ns"] != dir_mtime_ns
            dirty = set(cached["dirty_users"])
            cached["dirty_users"].clear()
            if not needs_full and not dir_changed and not dirty:
                return cached["total"]
        else:
            needs_full = True
            dir_changed = False
            dirty = set()

    if needs_full:
        scanned_mtime, per_user, total = _full_scan_connected_platforms(users_dir)
        with _index_lock:
            if len(_platform_index) >= _MAX_CACHED_ROOTS and key not in _platform_index:
                _platform_index.clear()
            _platform_index[key] = {
                "users_dir_mtime_ns": scanned_mtime,
                "per_user": per_user,
                "total": total,
                "dirty_users": set(),
                "last_full_scan_at": now_mono,
            }
        return total

    # Incremental update: only check added/removed dirs or explicitly dirty users.
    added_users: list[str] = []
    removed_users: list[str] = []
    if dir_changed:
        try:
            with os.scandir(users_dir) as entries:
                current_names = {e.name for e in entries if e.is_dir(follow_symlinks=False)}
        except OSError:
            with _index_lock:
                _platform_index.pop(key, None)
            return 0
        with _index_lock:
            entry = _platform_index.get(key)
            if entry is None:
                return _connected_platforms(root)
            existing_names = set(entry["per_user"].keys())
        added_users = list(current_names - existing_names)
        removed_users = list(existing_names - current_names)

    to_read = set(added_users) | (dirty - set(removed_users))
    updated_counts = {name: _read_user_connected_count(users_dir, name) for name in to_read}

    with _index_lock:
        entry = _platform_index.get(key)
        if entry is None:
            return sum(updated_counts.values())
        per_user = entry["per_user"]
        total = entry["total"]
        for name in removed_users:
            total -= per_user.pop(name, 0)
        for name, count in updated_counts.items():
            old = per_user.get(name, 0)
            per_user[name] = count
            total += count - old
        entry["total"] = max(0, total)
        entry["users_dir_mtime_ns"] = dir_mtime_ns
        return entry["total"]


def _login_slots(root: Path) -> dict:
    """Informational only: browser/login occupation never gates registration by itself."""
    key = _root_key(root)
    now_mono = time.monotonic()
    max_sessions = settings.LOGIN_MAX_SESSIONS
    with _index_lock:
        cached = _login_slots_cache.get(key)
        if (
            cached is not None
            and cached["max_sessions"] == max_sessions
            and (now_mono - cached["at"]) < _LOGIN_SLOTS_TTL_SECONDS
        ):
            return dict(cached["value"])
    try:
        snapshot = dict(login_capacity.capacity_snapshot(root))
    except Exception:
        logger.warning("容量快照中的浏览器会话状态不可读", exc_info=True)
        return {"unavailable": True}
    with _index_lock:
        if len(_login_slots_cache) >= _MAX_CACHED_ROOTS and key not in _login_slots_cache:
            _login_slots_cache.clear()
        _login_slots_cache[key] = {
            "at": now_mono,
            "max_sessions": max_sessions,
            "value": snapshot,
        }
    return dict(snapshot)


def collect_metrics(root: Path | None = None, *, now: datetime | None = None) -> dict:
    """Aggregate the admission metrics. Raises when a gating file cannot be read."""
    base = Path(root) if root else data_root()
    moment = now or _now()
    key = _root_key(base)
    with auth.identity_scope(None, None):
        users_file = base / "users.json"
        users_sig = _stat_sig(users_file)
        presence_sig, seen = _presence(base)
        combined_sig = (users_sig, presence_sig)

        activity_entry = None
        if users_sig is not None:
            with _index_lock:
                cached_act = _users_activity_cache.get(key)
                if cached_act is not None and cached_act["sig"] == combined_sig:
                    activity_entry = cached_act

        if activity_entry is None:
            users = auth._load_users(data_dir=base)
            if not isinstance(users, dict):
                users = {}
            records = {name: value for name, value in users.items() if isinstance(value, dict)}
            total_users = 0
            active_timestamps: list[datetime] = []
            for name, record in records.items():
                status = record.get("status")
                if status != "deleting":
                    total_users += 1
                if status == "active":
                    latest = _latest_activity(record, seen.get(name))
                    if latest is not None:
                        active_timestamps.append(latest)
            activity_entry = {
                "sig": combined_sig,
                "total_users": total_users,
                "active_timestamps": active_timestamps,
            }
            if users_sig is not None:
                with _index_lock:
                    if len(_users_activity_cache) >= _MAX_CACHED_ROOTS and key not in _users_activity_cache:
                        _users_activity_cache.clear()
                    _users_activity_cache[key] = activity_entry

        window = timedelta(days=settings.CAPACITY_ACTIVE_WINDOW_DAYS)
        active_users = sum(1 for ts in activity_entry["active_timestamps"] if moment - ts <= window)
        metrics = {
            "total_users": activity_entry["total_users"],
            "active_users": active_users,
            "connected_platforms": _connected_platforms(base),
            "active_window_days": settings.CAPACITY_ACTIVE_WINDOW_DAYS,
        }
        metrics["login_slots"] = _login_slots(base)
    return metrics


def _compute(base: Path, moment: datetime) -> CapacityDecision:
    manual = not settings.REGISTRATION_ENABLED
    limits = thresholds()
    metrics = None
    check_failed = False
    if settings.CAPACITY_GUARD_ENABLED:
        try:
            metrics = collect_metrics(base, now=moment)
        except Exception:
            check_failed = True
            logger.exception("容量阈值检查失败，按 fail-closed 暂停新注册")

    reasons: list[str] = []
    if manual:
        reasons.append(REASON_MANUAL)
    if check_failed:
        reasons.append(REASON_CHECK_FAILED)
    elif metrics is not None:
        for reason, field in _GATES:
            limit = limits[field]
            if limit > 0 and metrics[field] >= limit:
                reasons.append(reason)

    return CapacityDecision(
        registration_open=not reasons,
        reason=reasons[0] if reasons else None,
        reasons=tuple(reasons),
        metrics=metrics,
        thresholds=limits,
        manual_pause=manual,
        checked_at=moment.isoformat(),
    )


def _record_state(base: Path, decision: CapacityDecision) -> None:
    """Keep a username-free latch record of the last state change for operators."""
    key = str(base)
    signature = (decision.registration_open, decision.reasons)
    with _latch_lock:
        if _last_latch.get(key) == signature:
            return
        _last_latch[key] = signature
    if not settings.CAPACITY_GUARD_ENABLED:
        return
    record = {
        "version": 1,
        "updated_at": decision.checked_at,
        "registration_open": decision.registration_open,
        "reason": decision.reason,
        "reasons": list(decision.reasons),
        "thresholds": decision.thresholds,
        "metrics": decision.metrics,
    }
    try:
        locked_json_update(base / STATE_FILE, {}, lambda _: record)
    except Exception:
        logger.warning("容量状态记录写入失败；注册开关仍以实时统计为准", exc_info=True)


def reset_cache() -> None:
    global _mutation_seq
    with _cache_lock:
        _mutation_seq += 1
        _cache.update(key=None, at=0.0, value=None)
    with _index_lock:
        _platform_index.clear()
        _presence_cache.clear()
        _users_activity_cache.clear()
        _login_slots_cache.clear()


def _decision_cache_key(base: Path) -> tuple:
    return (
        _root_key(base),
        bool(settings.REGISTRATION_ENABLED),
        bool(settings.CAPACITY_GUARD_ENABLED),
        settings.CAPACITY_MAX_TOTAL_USERS,
        settings.CAPACITY_MAX_ACTIVE_USERS,
        settings.CAPACITY_MAX_CONNECTED_PLATFORMS,
        settings.CAPACITY_ACTIVE_WINDOW_DAYS,
        _mutation_seq,
    )


def evaluate(root: Path | None = None, *, now: datetime | None = None, force: bool = False) -> CapacityDecision:
    """Return the current admission decision.

    The result is memoized for a very short window so an anonymous page view
    cannot turn every request into a full data-directory scan.
    """
    base = Path(root) if root else data_root()
    moment = now or _now()
    key = _decision_cache_key(base)
    if not force and now is None:
        with _cache_lock:
            if _cache["key"] == key and (time.monotonic() - _cache["at"]) < _CACHE_TTL_SECONDS:
                return _cache["value"]
    decision = _compute(base, moment)
    if now is None:
        with _cache_lock:
            _cache.update(key=_decision_cache_key(base), at=time.monotonic(), value=decision)
    _record_state(base, decision)
    return decision


def registration_open(root: Path | None = None) -> bool:
    return evaluate(root).registration_open


def registration_notice(decision: CapacityDecision | None = None) -> dict:
    """Public, username-free copy for the register page and the API error."""
    decision = decision or evaluate()
    if decision.registration_open:
        return {"open": True, "reason": None, "reasons": [], "title": "", "badge": "",
                "paragraphs": [], "note": "", "thanks": "", "summary": ""}
    if decision.reason == REASON_MANUAL:
        copy = _MANUAL_COPY
    elif decision.reason == REASON_CHECK_FAILED:
        copy = _CHECK_COPY
    else:
        copy = _CAPACITY_COPY
    return {
        "open": False,
        "reason": decision.reason,
        "reasons": list(decision.reasons),
        "title": copy["title"],
        "badge": copy["badge"],
        "paragraphs": list(copy["paragraphs"]),
        "note": copy["note"],
        "thanks": copy["thanks"],
        "summary": copy["summary"],
    }


def closed_summary(decision: CapacityDecision) -> str:
    return registration_notice(decision)["summary"]


def remember_activity(username: str, root: Path | None = None, *, now: datetime | None = None) -> bool:
    """Best-effort presence stamp; a failure must never break the request."""
    username = (username or "").strip()
    if not username or not settings.CAPACITY_GUARD_ENABLED:
        return False
    base = Path(root) if root else data_root()
    moment = now or _now()
    key = (str(base), username)
    current = time.monotonic()
    with _touch_lock:
        previous = _last_touch.get(key)
        if previous is not None and current - previous < _TOUCH_MIN_INTERVAL_SECONDS:
            return False
        _last_touch[key] = current
    try:
        cutoff = moment - timedelta(days=_PRESENCE_RETENTION_DAYS)
        stamp = moment.isoformat()

        def apply(data):
            payload = data if isinstance(data, dict) else {}
            seen = payload.get("seen")
            seen = dict(seen) if isinstance(seen, dict) else {}
            seen[username] = stamp
            for name, value in list(seen.items()):
                parsed = _parse_time(value)
                if parsed is None or parsed < cutoff:
                    seen.pop(name, None)
            return {"version": 1, "seen": seen}

        locked_json_update(base / PRESENCE_FILE, {"version": 1, "seen": {}}, apply)
    except Exception:
        logger.warning("最近活动记录写入失败；容量判断继续使用登录时间", exc_info=True)
        with _touch_lock:
            _last_touch.pop(key, None)
        return False
    reset_cache()
    return True


def diagnostics(root: Path | None = None) -> dict:
    """Aggregate operator snapshot; also reports metrics while the guard is disabled."""
    base = Path(root) if root else data_root()
    decision = evaluate(base, force=True)
    snapshot = decision.as_dict()
    snapshot["guard_enabled"] = bool(settings.CAPACITY_GUARD_ENABLED)
    if snapshot["metrics"] is None:
        try:
            snapshot["metrics"] = collect_metrics(base)
        except Exception:
            snapshot["metrics"] = None
            snapshot["metrics_error"] = True
    return snapshot
