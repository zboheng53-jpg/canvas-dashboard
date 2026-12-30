"""Per-user Zhihuishu worker status, cache, and item state storage."""
import time
from pathlib import Path

import settings
from platform_state import PlatformStateStore
from storage import locked_json_update, read_json_file, write_json_file

from user_paths import DATA_DIR

_UNSET = object()

STATUS_DEFAULT = {
    "session": "not_logged_in",
    "worker": "unknown",
    "last_keepalive_at": None,
    "last_fetch_at": None,
    "last_success_at": None,
    "last_complete_sync_at": None,
    "sync_complete": None,
    "last_attempt_seq": 0,
    "last_error": "",
}


def _user_dir(username: str) -> Path:
    import auth
    if auth.DATA_DIR.resolve() == DATA_DIR.resolve() and auth.account_deletion_in_progress(username):
        raise RuntimeError('account deletion in progress')
    d = DATA_DIR / "users" / username
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_json(path: Path, default):
    return read_json_file(path, default)


def _write_json(path: Path, data):
    write_json_file(path, data)


def _status_file(username: str) -> Path:
    return _user_dir(username) / "zhihuishu_status.json"


def _cache_file(username: str) -> Path:
    return _user_dir(username) / "zhihuishu_cache.json"


def _state_file(username: str) -> Path:
    return _user_dir(username) / "zhihuishu_state.json"


_state_store = PlatformStateStore(_state_file, str, cache_filename="zhihuishu_cache.json")


def has_cache(username: str) -> bool:
    return _cache_file(username).exists()


def load_status(username: str) -> dict:
    status = STATUS_DEFAULT.copy()
    status.update(_read_json(_status_file(username), {}))
    return status


def save_status(username: str, updates: dict, *, new_connection=False) -> dict:
    def update(current):
        status = {**STATUS_DEFAULT, **current}
        prev_seq = int(status.get("last_attempt_seq") or 0)
        if new_connection or ('session' in updates and updates['session'] != status.get('session')):
            status['connection_revision'] = int(status.get('connection_revision', 0)) + 1
        status.update(updates)
        if "last_attempt_seq" in updates and updates["last_attempt_seq"] is not None:
            status["last_attempt_seq"] = max(prev_seq, int(updates["last_attempt_seq"]))
        return status
    return locked_json_update(_status_file(username), {}, update)


def reset_status(username: str) -> None:
    locked_json_update(_status_file(username), {}, lambda current: {
        "connection_revision": int(current.get("connection_revision", 0)) + 1,
    })


def save_cache(
    username: str,
    items: list[dict],
    fetched_at: float | None | object = _UNSET,
    *,
    sync_complete: bool = True,
    attempt_seq: int | None = None,
) -> dict:
    resolved_fetched_at = time.time() if fetched_at is _UNSET else fetched_at
    if resolved_fetched_at is None and sync_complete:
        resolved_fetched_at = time.time()
    cache = {
        "items": items,
        "fetched_at": resolved_fetched_at,
        "sync_complete": bool(sync_complete),
    }
    if attempt_seq is not None:
        cache["last_attempt_seq"] = int(attempt_seq)
    _write_json(_cache_file(username), cache)
    return cache


def load_cache(username: str, stale_after_seconds: int = settings.ZHIHUISHU_CACHE_STALE_SECONDS) -> dict:
    path = _cache_file(username)
    cache = _read_json(path, {"items": [], "fetched_at": None})
    fetched_at = cache.get("fetched_at")
    sync_complete = bool(cache.get("sync_complete", True))
    stale = True
    if fetched_at is not None and sync_complete:
        stale = (time.time() - float(fetched_at)) > stale_after_seconds
    return {
        "items": cache.get("items", []),
        "fetched_at": fetched_at,
        "stale": stale,
        "sync_complete": sync_complete,
        "has_cache": path.exists(),
    }


def load_state(username: str) -> dict:
    return _state_store.load(username)


def save_state(username: str, state: dict) -> dict:
    return _state_store.save(username, state)


def update_state(username: str, action: str, item_id) -> dict:
    return _state_store.update(username, action, item_id)


def update_override(username: str, item_id, patch=None, restore=False) -> dict:
    return _state_store.update_override(username, item_id, patch, restore)
