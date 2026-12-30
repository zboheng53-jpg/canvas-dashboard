"""Short submission/status requests for explicitly requested upstream operations.

Phase 3 interactive lane physical isolation:
Interactive operations (login, send SMS, captcha, MFA/IAM verify, noVNC launch)
execute in a dedicated ``interactive_lane`` thread pool completely isolated from
the 6-worker ``http_sync`` background pool, eliminating 429s and head-of-line
blocking caused by slow background sync jobs.
"""
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
import logging
import secrets
import threading
import time

from flask import copy_current_request_context, current_app, jsonify, session, request

import auth
import settings
from runtime_metrics import event

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_tasks = {}
TASK_TTL_SECONDS = 600
_DEFAULT_MAX_TASKS = settings.REMOTE_OPERATIONS_MAX_TASKS
MAX_TASKS = _DEFAULT_MAX_TASKS

INTERACTIVE_LANE_MAX_WORKERS = max(
    4,
    settings.env_int("CANVAS_DASHBOARD_INTERACTIVE_LANE_WORKERS", 16),
)
INTERACTIVE_LANE_MAX_JOBS = max(
    INTERACTIVE_LANE_MAX_WORKERS,
    settings.REMOTE_OPERATIONS_MAX_TASKS,
)
_interactive_executor = ThreadPoolExecutor(
    max_workers=INTERACTIVE_LANE_MAX_WORKERS,
    thread_name_prefix="interactive-lane",
)
_interactive_lock = threading.Lock()
_active_interactive_jobs = {}
_interactive_stats = {"success": 0, "failed": 0, "cancelled": 0}


def is_interactive_active(username, platform=None, job_type=None):
    """Return True if the user has an active interactive lane operation."""
    with _interactive_lock:
        if platform is not None and job_type is not None:
            return (username, platform, job_type) in _active_interactive_jobs
        if platform is not None:
            return any(k[0] == username and k[1] == platform for k in _active_interactive_jobs)
        return any(k[0] == username for k in _active_interactive_jobs)


def interactive_lane_snapshot():
    """Return live metrics for the physically isolated interactive lane."""
    with _interactive_lock:
        now = time.monotonic()
        return {
            "lane": "interactive",
            "max_workers": INTERACTIVE_LANE_MAX_WORKERS,
            "max_jobs": INTERACTIVE_LANE_MAX_JOBS,
            "queued": sum(job["state"] == "queued" for job in _active_interactive_jobs.values()),
            "running": sum(job["state"] == "running" for job in _active_interactive_jobs.values()),
            "oldest_job_seconds": round(
                max((now - job["at"] for job in _active_interactive_jobs.values()), default=0.0),
                3,
            ),
            "stats": dict(_interactive_stats),
        }


def _submit_interactive_lane(username, identity, platform, job_type, run_fn, *, on_finished=None):
    """Submit an interactive operation to the isolated ``interactive_lane`` pool."""
    auth.check_operation_identity(username)
    key = (username, platform, job_type)
    job = {"state": "queued", "at": time.monotonic()}
    with _interactive_lock:
        if key in _active_interactive_jobs or len(_active_interactive_jobs) >= INTERACTIVE_LANE_MAX_JOBS:
            return False
        _active_interactive_jobs[key] = job
    event("interactive_op", platform=platform, job_type=job_type, state="queued")

    def worker():
        started = time.monotonic()
        outcome = "cancelled"
        try:
            with auth.identity_scope(username, identity):
                auth.check_operation_identity(username)
                with _interactive_lock:
                    job["state"] = "running"
                event(
                    "interactive_op",
                    platform=platform,
                    job_type=job_type,
                    state="running",
                    queue_seconds=round(started - job["at"], 3),
                )
                result = run_fn()
                outcome = "failed" if isinstance(result, dict) and result.get("ok") is False else "success"
        except auth.AccountIdentityChanged:
            outcome = "cancelled"
        except Exception as exc:
            outcome = "failed"
            logger.warning(
                "Interactive lane operation failed: platform=%s error_type=%s",
                platform,
                type(exc).__name__,
            )
        finally:
            if on_finished:
                try:
                    on_finished()
                except Exception as exc:
                    logger.warning(
                        "Interactive completion callback failed: platform=%s error_type=%s",
                        platform,
                        type(exc).__name__,
                    )
            duration = round(time.monotonic() - started, 3)
            with _interactive_lock:
                _interactive_stats[outcome] = _interactive_stats.get(outcome, 0) + 1
                if _active_interactive_jobs.get(key) is job:
                    _active_interactive_jobs.pop(key, None)
            event(
                "interactive_op",
                platform=platform,
                job_type=job_type,
                state=outcome,
                duration_seconds=duration,
            )

    try:
        _interactive_executor.submit(worker)
    except Exception:
        with _interactive_lock:
            if _active_interactive_jobs.get(key) is job:
                _active_interactive_jobs.pop(key, None)
        raise
    return True


def background_operation(platform, job_type):
    def decorate(view):
        @wraps(view)
        def submit(*args, **kwargs):
            if request.content_length and request.content_length > 16384:
                return jsonify({"ok": False, "error": "认证请求体过大"}), 413
            # Waitress closes its input after the 202 response. Cache the small
            # body before copying the request for a potentially queued worker.
            if len(request.get_data(cache=True)) > 16384:
                return jsonify({"ok": False, "error": "认证请求体过大"}), 413
            username = session["username"]
            identity = auth.session_identity(username)
            if identity is None:
                return jsonify({"ok": False, "code": "account_inactive", "error": "请重新登录"}), 401
            token = secrets.token_urlsafe(24)
            now = time.monotonic()
            lane_key = (username, platform, job_type)
            with _lock:
                for key in list(_tasks):
                    if _tasks[key]["state"] == "done" and now - _tasks[key]["updated"] > TASK_TTL_SECONDS:
                        _tasks.pop(key)
                max_tasks = MAX_TASKS if MAX_TASKS != _DEFAULT_MAX_TASKS else settings.REMOTE_OPERATIONS_MAX_TASKS
                if len(_tasks) >= max_tasks:
                    completed = [key for key in _tasks if _tasks[key]["state"] == "done"]
                    if completed:
                        _tasks.pop(completed[0])
                    else:
                        return jsonify({"ok": False, "code": "sync_capacity", "error": "后台任务已满，请稍后重试"}), 429, {"Retry-After": "30"}
                task = {
                    "username": username,
                    "identity": identity,
                    "lane_key": lane_key,
                    "state": "queued",
                    "updated": now,
                }
                _tasks[token] = task
            app = current_app._get_current_object()

            @copy_current_request_context
            def run():
                with _lock:
                    task["state"] = "running"
                with auth.identity_scope(username, identity):
                    try:
                        response = app.make_response(view(*args, **kwargs))
                        result = response.get_json() or {"ok": False, "error": "后台操作返回无效结果"}
                        status = response.status_code
                        headers = {key: response.headers[key] for key in ("Retry-After",) if key in response.headers}
                    except auth.AccountIdentityChanged:
                        headers = {}
                        result, status = {"ok": False, "code": "account_changed", "error": "账户已变更，操作已取消"}, 409
                    except Exception as exc:
                        headers = {}
                        # Keep the task inspectable and never put exception text in logs/results.
                        event("operation_error", platform=platform, error_type=type(exc).__name__)
                        result, status = {"ok": False, "error": "后台操作失败，请稍后重试"}, 502
                with _lock:
                    task.update(state="done", result=result, result_status=status, result_headers=headers, updated=time.monotonic())
                return result

            def finished():
                with _lock:
                    if task["state"] != "done":
                        task.update(state="done", result={"ok": False, "error": "任务已取消"},
                                    result_status=409, updated=time.monotonic())
            accepted = _submit_interactive_lane(
                username,
                identity,
                platform,
                job_type,
                run,
                on_finished=finished,
            )
            if not accepted:
                with _lock:
                    _tasks.pop(token, None)
                return jsonify({"ok": False, "code": "sync_capacity", "error": "已有同类操作或队列已满，请稍后重试"}), 429, {"Retry-After": "30"}
            return jsonify({"ok": True, "async_task": True, "state": "queued",
                            "status_url": "/api/operations/" + token}), 202
        return submit
    return decorate


def task_status(token, username):
    with _lock:
        task = _tasks.get(token)
        if not task or task["username"] != username or task["identity"] != auth.session_identity(username):
            return {"ok": False, "error": "任务不存在或已过期"}, 404
        if task["state"] != "done":
            lane_key = task.get("lane_key")
            still_active = (
                is_interactive_active(*lane_key)
                if lane_key is not None
                else is_interactive_active(username)
            )
            if not still_active:
                task.update(state="done", result={"ok": False, "error": "任务已取消"}, result_status=409)
        return {key: task[key] for key in ("state", "result", "result_status", "result_headers") if key in task} | {"ok": True}, 200
