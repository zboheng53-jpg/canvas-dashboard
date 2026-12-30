"""Cache-first projections and refresh submission for token-based HTTP platforms."""
import time

import auth
import http_sync
import platform_sync
import sync_credibility
from storage import read_json_file
from user_paths import user_dir


def _client(platform):
    if platform == "zhixuemeng":
        import zhixuemeng_client
        return zhixuemeng_client
    if platform == "ketangpai":
        import ketangpai_client
        return ketangpai_client
    raise ValueError("unsupported HTTP platform")


def _revision(username, platform):
    return read_json_file(user_dir(username) / "config.json", {}).get(platform + "_connection_revision", 0)


def _is_needs_reauth(result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("needs_reauth"):
        return True
    if result.get("sync_state") == "auth_expired":
        return True
    code = str(result.get("code") or "").strip().lower()
    if code in ("needs_reauth", "auth_expired", "token_expired", "unauthorized"):
        return True
    err = str(result.get("error") or "").lower()
    return any(kw in err for kw in ("登录态", "重新登录", "token失效", "token过期", "未授权", "unauthorized"))


def _outcome_from_result(platform: str, result: dict | None, *, has_cache: bool) -> sync_credibility.SyncOutcome:
    """Derive a structured SyncOutcome from a legacy or monkeypatched fetch result dict."""
    if not isinstance(result, dict):
        return sync_credibility.SyncOutcome(
            platform=platform,
            sync_state="transient_failure",
            has_cache=has_cache,
            error_code="sync_failed",
            error_message="同步失败，已保留上次可信数据",
        )

    needs_reauth = _is_needs_reauth(result)
    explicit_state = result.get("sync_state")
    failed_courses = [str(c) for c in (result.get("failed_courses") or []) if c]
    unconfirmed_scopes = list(result.get("unconfirmed_scopes") or [])
    if not unconfirmed_scopes and failed_courses:
        unconfirmed_scopes = [
            sync_credibility.SyncScope(
                id=c,
                name=c,
                status="unconfirmed",
                reason=result.get("error"),
                error_code=result.get("code") or "sync_incomplete",
            ).to_dict()
            for c in failed_courses
        ]
    confirmed_scopes = list(result.get("confirmed_scopes") or [])
    anomaly_code = result.get("anomaly_code") or (
        result.get("code") if result.get("schema_anomaly") else None
    )
    anomaly_message = result.get("anomaly_message") or (
        result.get("error") if result.get("schema_anomaly") else None
    )

    if explicit_state in sync_credibility.SYNC_STATE_SET:
        sync_state = str(explicit_state)
    elif needs_reauth:
        sync_state = "auth_expired"
    elif result.get("schema_anomaly") or anomaly_code:
        sync_state = "schema_anomaly"
    elif result.get("partial") or (result.get("sync_complete") is False and not needs_reauth):
        sync_state = "partial_success"
    elif platform_sync.is_complete_result(result):
        items = result.get("items")
        sync_state = "complete_empty" if isinstance(items, list) and len(items) == 0 else "complete_success"
    else:
        sync_state = "transient_failure"

    if sync_state == "auth_expired":
        error_code = "needs_reauth"
        error_message = result.get("error") or "登录态已失效，请重新登录"
    elif sync_state == "schema_anomaly":
        error_code = result.get("code") or anomaly_code or "schema_anomaly"
        error_message = anomaly_message or result.get("error") or "平台数据结构异常，已保留上次数据"
    elif sync_state == "partial_success":
        error_code = "sync_incomplete"
        if result.get("error"):
            error_message = result["error"]
        elif failed_courses:
            error_message = f"部分课程同步失败（{'、'.join(failed_courses[:5])}），已保留上次可信数据"
        else:
            error_message = "部分课程同步失败，已保留上次可信数据"
    elif sync_state in sync_credibility.COMPLETE_SYNC_STATES:
        error_code = None
        error_message = None
    else:
        error_code = result.get("code") or "sync_failed"
        error_message = result.get("error") or "同步失败，已保留上次可信数据"

    directory_confirmed = result.get("directory_confirmed")
    expected_scope_count = result.get("expected_scope_count")
    if directory_confirmed is False:
        expected_scope_count = None

    return sync_credibility.SyncOutcome(
        platform=platform,
        sync_state=sync_state,
        has_cache=has_cache,
        directory_confirmed=directory_confirmed,
        expected_scope_count=expected_scope_count,
        confirmed_scopes=confirmed_scopes,
        unconfirmed_scopes=unconfirmed_scopes,
        item_counts=result.get("item_counts") or {},
        anomaly_code=anomaly_code if sync_state in ("schema_anomaly", "partial_success") else None,
        anomaly_message=anomaly_message if sync_state in ("schema_anomaly", "partial_success") else None,
        error_code=error_code,
        error_message=error_message,
        next_retry_at=result.get("next_retry_at"),
    )


def cached_assignments(username, platform, course=None):
    client = _client(platform)
    path = user_dir(username) / (platform + "_cache.json")
    cache = read_json_file(path, {})
    connected = client.has_token(username)
    items = list(cache.get("items", []))
    if course:
        course_str = str(course)
        marker = "courseCode=" if platform == "zhixuemeng" else "courseId="
        items = [
            i for i in items
            if str(i.get("course_id") or "") == course_str
            or (marker + course_str) in (i.get("url") or "")
        ]
    sync_complete = bool(cache.get("sync_complete", False))
    is_stale = (not sync_complete) or (time.time() - float(cache.get("_ts", 0) or 0) >= client.CACHE_TTL)
    return {
        "ok": connected or path.exists(),
        "items": items,
        "courses": cache.get("courses", []),
        "has_cache": path.exists(),
        "cached": True,
        "need_setup": not connected,
        "disconnected": not connected and path.exists(),
        "stale": is_stale,
        "sync_complete": sync_complete,
    }


def start_refresh(username, platform, *, retry_reauth=False):
    client = _client(platform)
    with auth.account_operation(username):
        if not client.has_token(username):
            return False
        initial_identity = http_sync.get_account_identity(username)
        revision = _revision(username, platform)

    attempt_seq, attempt_started_at = platform_sync.begin_sync_attempt()

    def current():
        if initial_identity is not None and http_sync.get_account_identity(username) != initial_identity:
            return False
        return client.has_token(username) and _revision(username, platform) == revision

    def refresh():
        cur_attempt = http_sync.current_sync_attempt()
        cur_seq, cur_started = cur_attempt if cur_attempt is not None else (attempt_seq, attempt_started_at)
        try:
            result = client.fetch_assignments(
                username,
                force_fetch=True,
                attempt_seq=cur_seq,
                attempt_started_at=cur_started,
                expected_identity=initial_identity,
                revision_check=current,
                commit_sync=True,
            )
        except TypeError:
            result = client.fetch_assignments(username, force_fetch=True)

        if isinstance(result, dict) and result.get("_sync_committed") is True:
            return result

        u_dir = user_dir(username)
        has_cache = (u_dir / (platform + "_cache.json")).exists()
        outcome = _outcome_from_result(platform, result if isinstance(result, dict) else None, has_cache=has_cache)
        commit_res = platform_sync.commit_sync_writeback(
            username,
            platform,
            attempt_seq=cur_seq,
            attempt_started_at=cur_started,
            outcome=outcome,
            write_cache_fn=None,
            expected_identity=initial_identity,
            revision_check=current,
            base_dir=u_dir,
        )
        merged = dict(result) if isinstance(result, dict) else {}
        merged.update({
            "committed": commit_res["committed"],
            "reason": commit_res["reason"],
            "ok": commit_res["ok"] if commit_res["committed"] else False,
            "sync_state": commit_res.get("sync_state"),
            "status": commit_res["status"],
        })
        return merged

    return http_sync.submit_http_sync(
        username,
        platform,
        refresh,
        write_check=current,
        retry_reauth=retry_reauth,
        attempt_seq=attempt_seq,
        attempt_started_at=attempt_started_at,
    )
