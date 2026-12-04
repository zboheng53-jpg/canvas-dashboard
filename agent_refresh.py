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


def _refresh(username, now):
    if not any(token["protocol"] == 2 and not token["is_expired"] for token in agent_auth.get_token_info(username)["tokens"]):
        return
    starters = {
        "canvas": canvas_auth.start_background_refresh,
        "haoke": haoke_client.start_background_refresh,
        "zhixuemeng": lambda name: platform_http.start_refresh(name, "zhixuemeng"),
        "ketangpai": lambda name: platform_http.start_refresh(name, "ketangpai"),
        "tongjioj": tongji_oj_client.start_background_refresh,
    }
    states = platform_sync.load(username)["platforms"]
    for platform, start in starters.items():
        state = states[platform]
        if state["connection_state"] in {"disconnected", "needs_reauth"}:
            continue
        # Existing clients check whether platform credentials are configured.
        attempted = state["last_attempt_at"]
        if not attempted or now - datetime.fromisoformat(attempted) >= REFRESH_INTERVAL:
            start(username)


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
