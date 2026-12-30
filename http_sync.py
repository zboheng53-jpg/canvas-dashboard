"""One bounded HTTP budget for all accounts and platforms (one Web process)."""
from contextvars import ContextVar
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import auth
import platform_sync
import settings
import sync_credibility
from runtime_metrics import event
from storage import write_json_file
from user_paths import DATA_DIR

logger = logging.getLogger(__name__)
HTTP_SYNC_MAX_WORKERS = settings.HTTP_SYNC_MAX_WORKERS
HTTP_SYNC_MAX_JOBS = settings.HTTP_SYNC_MAX_JOBS
SNAPSHOT_PERSIST_INTERVAL_SECONDS = 5.0
_executor = ThreadPoolExecutor(max_workers=HTTP_SYNC_MAX_WORKERS, thread_name_prefix="http-sync")
_lock = threading.Lock()
_active_jobs = {}
_platforms = {}
_current_attempt: ContextVar[tuple[int, str] | None] = ContextVar("_http_sync_attempt", default=None)
_snapshot_lock = threading.Lock()
_latest_snapshot = None
_last_persist_at = 0.0
_pending_persist = None
_snapshot_event = threading.Event()
_snapshot_thread = None


def _snapshot_writer_loop():
    while True:
        _snapshot_event.wait()
        _snapshot_event.clear()
        with _snapshot_lock:
            item = _pending_persist
            globals()["_pending_persist"] = None
        if item is None:
            continue
        target_path, payload = item
        try:
            write_json_file(target_path, payload, fsync=False)
        except OSError:
            logger.warning("Could not save HTTP queue metrics")


def _ensure_snapshot_writer():
    global _snapshot_thread
    if _snapshot_thread is None or not _snapshot_thread.is_alive():
        _snapshot_thread = threading.Thread(
            target=_snapshot_writer_loop,
            name="http-sync-snapshot",
            daemon=True,
        )
        _snapshot_thread.start()


def get_account_identity(username):
    return auth.session_identity(username)


def current_sync_attempt() -> tuple[int, str] | None:
    """Return ``(attempt_seq, attempt_started_at)`` for the active http_sync worker job, if any."""
    return _current_attempt.get()


def is_refreshing(username, platform, job_type="refresh"):
    with _lock:
        return (username, platform, job_type) in _active_jobs


def is_any_refreshing(username):
    with _lock:
        return any(key[0] == username for key in _active_jobs)


def snapshot():
    with _lock:
        now = time.monotonic()
        return {
            "max_workers": HTTP_SYNC_MAX_WORKERS, "max_jobs": HTTP_SYNC_MAX_JOBS,
            "queued": sum(job["state"] == "queued" for job in _active_jobs.values()),
            "running": sum(job["state"] == "running" for job in _active_jobs.values()),
            "oldest_job_seconds": round(max((now - job["at"] for job in _active_jobs.values()), default=0), 3),
            "platforms": {platform: dict(stats) | {
                state: sum(key[1] == platform and job["state"] == state for key, job in _active_jobs.items())
                for state in ("queued", "running")
            } for platform, stats in _platforms.items()},
        }


get_snapshot = snapshot


def _record_snapshot(*, force: bool = False):
    """Keep live snapshot in memory and throttle non-blocking disk persistence."""
    global _latest_snapshot, _last_persist_at, _pending_persist
    payload = {"at": time.time(), **snapshot()}
    now = time.monotonic()
    should_persist = False
    with _snapshot_lock:
        _latest_snapshot = payload
        if force or (now - _last_persist_at) >= SNAPSHOT_PERSIST_INTERVAL_SECONDS:
            _last_persist_at = now
            should_persist = True
            if not force:
                _pending_persist = (DATA_DIR / "runtime_sync_snapshot.json", payload)
                _ensure_snapshot_writer()
    if force:
        try:
            write_json_file(DATA_DIR / "runtime_sync_snapshot.json", payload, fsync=False)
        except OSError:
            logger.warning("Could not save HTTP queue metrics")
    elif should_persist:
        _snapshot_event.set()


def flush_snapshot():
    """Synchronously persist the latest sync snapshot without fsync."""
    _record_snapshot(force=True)


def submit_http_sync(username, platform, sync_fn, is_connected_fn=None, *,
                     job_type="refresh", write_check=None, system=False, on_finished=None,
                     retry_reauth=False, attempt_seq=None, attempt_started_at=None):
    if not system:
        auth.check_operation_identity(username)
    identity = None if system else get_account_identity(username)
    if not system:
        auth.check_operation_identity(username)
    if identity is None and not system:
        return False
    check_reauth = not system and job_type == "refresh" and platform in platform_sync.PLATFORMS and not retry_reauth
    if check_reauth and platform_sync.get(username, platform)["connection_state"] == "needs_reauth":
        return False
    if attempt_seq is None or attempt_started_at is None:
        alloc_seq, alloc_started = platform_sync.begin_sync_attempt()
        attempt_seq = alloc_seq if attempt_seq is None else attempt_seq
        attempt_started_at = alloc_started if attempt_started_at is None else attempt_started_at
    key = (username, platform, job_type)
    job = {
        "state": "queued",
        "at": time.monotonic(),
        "attempt_seq": attempt_seq,
        "attempt_started_at": attempt_started_at,
    }
    with _lock:
        if key in _active_jobs or len(_active_jobs) >= HTTP_SYNC_MAX_JOBS:
            return False
        _active_jobs[key] = job
        _platforms.setdefault(platform, {"success": 0, "failed": 0, "cancelled": 0,
                                        "duration_seconds": None, "last_success_at": None})
    event("sync", platform=platform, job_type=job_type, state="queued")
    _record_snapshot()

    def worker():
        started = time.monotonic()
        state = "cancelled"
        attempt_token = _current_attempt.set((attempt_seq, attempt_started_at))
        try:
            with auth.identity_scope(username, identity, write_check):
                if not system:
                    auth.check_operation_identity(username)
                if check_reauth and platform_sync.get(username, platform)["connection_state"] == "needs_reauth":
                    return
                if is_connected_fn and not is_connected_fn(username):
                    return
                if write_check and not write_check():
                    return
                with _lock:
                    job["state"] = "running"
                event("sync", platform=platform, job_type=job_type, state="running",
                      queue_seconds=round(started - job["at"], 3))
                _record_snapshot()
                result = sync_fn()
                if isinstance(result, sync_credibility.SyncOutcome):
                    state = "success" if result.is_complete else "failed"
                elif isinstance(result, dict):
                    if result.get("committed") is False and result.get("reason") in (
                        "stale_attempt",
                        "identity_changed",
                        "revision_changed",
                    ):
                        state = "cancelled"
                    else:
                        state = "failed" if not platform_sync.is_complete_result(result) else "success"
                else:
                    state = "success"
        except auth.AccountIdentityChanged:
            state = "cancelled"
        except Exception as exc:
            state = "failed"
            logger.warning("HTTP sync failed: platform=%s error_type=%s", platform, type(exc).__name__)
        finally:
            _current_attempt.reset(attempt_token)
            if on_finished:
                try:
                    on_finished()
                except Exception as exc:
                    logger.warning("HTTP completion callback failed: platform=%s error_type=%s", platform, type(exc).__name__)
            duration = round(time.monotonic() - started, 3)
            with _lock:
                stats = _platforms[platform]
                stats[state] += 1
                stats["duration_seconds"] = duration
                if state == "success":
                    stats["last_success_at"] = time.time()
                if _active_jobs.get(key) is job:
                    _active_jobs.pop(key, None)
            event("sync", platform=platform, job_type=job_type, state=state, duration_seconds=duration)
            _record_snapshot()
    try:
        _executor.submit(worker)
    except Exception:
        with _lock:
            _active_jobs.pop(key, None)
        raise
    return True
