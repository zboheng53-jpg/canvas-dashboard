"""Refresh connected Agent accounts through the existing bounded HTTP workers."""
from datetime import datetime, timedelta
import logging
import threading

import agent_auth
import auth
import canvas_auth
import haoke_client
import http_sync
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
    return _dispatch(username, states, platform_sync.PLATFORMS, now, REFRESH_INTERVAL, periodic=True)


def request_refresh(username, sources=None, cooldown=MANUAL_REFRESH_COOLDOWN, *, status_snapshot=None):
    """Trigger bounded background refresh for connected HTTP platforms with cooldown protection."""
    states = status_snapshot if isinstance(status_snapshot, dict) else platform_sync.load(username)["platforms"]
    requested = sources or platform_sync.PLATFORMS
    return _dispatch(username, states, requested, datetime.now(platform_sync.CST), cooldown)


def _dispatch(username, states, requested, now, cooldown, *, periodic=False):
    starters = _starters()
    result = {
        "triggered": [], "already_refreshing": [], "dispatch_failed": [],
        "skipped_cooldown": [], "retry_eligible_at": {},
        "offline_or_unconfigured": [], "worker_managed": [],
    }
    for platform in dict.fromkeys(requested):
        if platform not in platform_sync.PLATFORMS:
            continue
        if platform not in starters:
            result["worker_managed"].append(platform)
            continue
        try:
            state = states[platform]
            # Old accounts can have saved credentials but no sync metadata.
            # All starters except Haoke check credentials before submitting.
            legacy = periodic and state["connection_state"] == "unconfigured"
            if state["connection_state"] != "connected" and not legacy:
                result["offline_or_unconfigured"].append(platform)
                continue
            if http_sync.is_refreshing(username, platform):
                result["already_refreshing"].append(platform)
                continue
            attempted = _parse_iso(state.get("last_attempt_at"))
            eligible = max(attempted + cooldown if attempted else now,
                           _parse_iso(state.get("next_retry_at")) or now)
            if eligible > now:
                result["skipped_cooldown"].append(platform)
                result["retry_eligible_at"][platform] = eligible.isoformat()
                continue
            if legacy and platform == "haoke" and not haoke_client.has_credentials(username):
                result["offline_or_unconfigured"].append(platform)
            elif starters[platform](username):
                result["triggered"].append(platform)
            elif http_sync.is_refreshing(username, platform):
                # Another request won the race for this queue slot.
                result["already_refreshing"].append(platform)
            elif legacy:
                result["offline_or_unconfigured"].append(platform)
            else:
                result["dispatch_failed"].append(platform)
        except Exception:
            logger.exception("Agent refresh dispatch failed for %s", platform)
            result["dispatch_failed"].append(platform)
    return result


def request_unconfirmed_refresh(username, credibility):
    """Catch a missed timer on aging HTTP data, before it becomes stale."""
    platforms = credibility.get("platforms") or {}
    sources = [
        platform for platform in platform_sync.PLATFORMS
        if (platforms.get(platform) or {}).get("connection_state") == "connected"
        and (platforms[platform].get("is_degraded")
             or (platform != "zhihuishu" and platforms[platform].get("freshness") == "aging"))
    ]
    if not sources:
        return None
    check = request_refresh(username, sources=sources, status_snapshot=platforms)
    for source in check["triggered"] + check.get("already_refreshing", []):
        platforms[source]["refreshing"] = True
        platforms[source]["ui_badge"] = "同步中…"
    return {"checked": sources, **check}


def start():
    """Start once in the serving process, never during application import."""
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
                    except Exception:
                        logger.exception("Agent refresh dispatch failed")
            except Exception:
                logger.exception("Could not enumerate Agent refresh accounts")
            stop.wait(60)

    threading.Thread(target=loop, name="agent-refresh", daemon=True).start()
    return stop
