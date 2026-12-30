"""Refresh connected Agent accounts through the existing bounded HTTP workers."""
from datetime import datetime, timedelta
import logging
import threading

import agent_auth
import auth
import canvas_auth
import haoke_client
import platform_http
import platform_sync
import tongji_oj_client

logger = logging.getLogger(__name__)
REFRESH_INTERVAL = timedelta(minutes=15)
MANUAL_REFRESH_COOLDOWN = timedelta(minutes=5)


def _starters():
    return {
        "canvas": canvas_auth.start_background_refresh,
        "haoke": haoke_client.start_background_refresh,
        "zhixuemeng": lambda name: platform_http.start_refresh(name, "zhixuemeng"),
        "ketangpai": lambda name: platform_http.start_refresh(name, "ketangpai"),
        "tongjioj": tongji_oj_client.start_background_refresh,
    }


def _parse_iso(raw):
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=platform_sync.CST) if dt.tzinfo is None else dt.astimezone(platform_sync.CST)
    except (ValueError, TypeError):
        return None


def _refresh(username, now):
    if not any(token["protocol"] == 2 and not token["is_expired"] for token in agent_auth.get_token_info(username)["tokens"]):
        return
    states = platform_sync.load(username)["platforms"]
    for platform, start in _starters().items():
        state = states[platform]
        if state["connection_state"] in {"disconnected", "needs_reauth"}:
            continue
        # Existing clients check whether platform credentials are configured.
        attempted = _parse_iso(state["last_attempt_at"])
        if not attempted or now - attempted >= REFRESH_INTERVAL:
            start(username)


def request_refresh(username, sources=None, cooldown=MANUAL_REFRESH_COOLDOWN, *, status_snapshot=None):
    """Trigger bounded background refresh for connected HTTP platforms with cooldown protection."""
    now = datetime.now(platform_sync.CST)
    starters = _starters()
    states = status_snapshot if isinstance(status_snapshot, dict) else platform_sync.load(username)["platforms"]
    requested = list(sources) if sources else list(platform_sync.PLATFORMS)
    triggered = []
    skipped_cooldown = []
    offline_or_unconfigured = []
    worker_managed = []
    for platform in requested:
        if platform not in platform_sync.PLATFORMS:
            continue
        state = states[platform]
        if platform not in starters:
            worker_managed.append(platform)
            continue
        if state["connection_state"] in {"unconfigured", "disconnected", "needs_reauth"}:
            offline_or_unconfigured.append(platform)
            continue
        attempted = _parse_iso(state["last_attempt_at"])
        if attempted and now - attempted < cooldown:
            skipped_cooldown.append(platform)
            continue
        if starters[platform](username):
            triggered.append(platform)
        else:
            offline_or_unconfigured.append(platform)
    return {
        "triggered": triggered,
        "skipped_cooldown": skipped_cooldown,
        "offline_or_unconfigured": offline_or_unconfigured,
        "worker_managed": worker_managed,
    }


def request_unconfirmed_refresh(username, credibility):
    """Queue bounded retries for connected platforms whose data is unconfirmed."""
    platforms = credibility.get("platforms") or {}
    sources = [
        platform for platform in platform_sync.PLATFORMS
        if (platforms.get(platform) or {}).get("connection_state") == "connected"
        and (platforms.get(platform) or {}).get("is_degraded")
    ]
    if not sources:
        return None
    try:
        return {"checked": sources, **request_refresh(username, sources=sources, status_snapshot=platforms)}
    except Exception:
        logger.exception("Could not queue retry for unconfirmed platform sync")
        return {"checked": sources, "triggered": [], "dispatch_failed": sources}


def start():
    """Called once by the production Waitress entry point."""
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            try:
                users = auth.active_usernames()
                now = datetime.now(platform_sync.CST)
                for username in users:
                    if stop.is_set():
                        break
                    try:
                        identity = auth.session_identity(username)
                        if identity is not None:
                            with auth.identity_scope(username, identity):
                                _refresh(username, now)
                    except (ValueError, RuntimeError, OSError):
                        logger.exception("Agent refresh dispatch failed")
            except (RuntimeError, OSError):
                logger.exception("Could not enumerate Agent refresh accounts")
            stop.wait(60)

    threading.Thread(target=loop, name="agent-refresh", daemon=True).start()
    return stop
