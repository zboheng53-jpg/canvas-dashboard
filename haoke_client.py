"""Haoke Platform (Zhitu AI Haoke) client for Tongji University.

Login flow:
  1. POST /api/auth/getRsaKey  with {"encType":"aes", "requestId"} -> {keyId, key}
  2. AES-256-ECB encrypt password with the server-provided key (Base64 decoded)
  3. POST /api/auth/userNoLogin -> token in response body and haoke-token cookie
  4. Use token as Authorization: Bearer for subsequent API calls
"""
from collections.abc import Mapping
import json
import logging
import auth
import threading
import time
import uuid
import base64
from datetime import datetime, timezone, timedelta

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from cryptography.fernet import Fernet

import settings
import platform_sync
import sync_credibility
from credential_vault import SchemaAnomalyError
from platform_state import PlatformStateStore, state_to_retention_map
from platforms.base import merge_platform_items_with_retention
from storage import load_or_create_bytes, locked_json_update, read_json_file, write_json_file
from sync_credibility import SyncOutcome, SyncScope
from time_semantics import now_shanghai
from user_paths import user_dir, DATA_DIR

logger = logging.getLogger(__name__)

BASE_URL = settings.HAOKE_BASE_URL
TENANT_ID = settings.HAOKE_TENANT_ID  # Tongji University tenant ID
CST = timezone(timedelta(hours=8))
_state_store = PlatformStateStore(lambda username: user_dir(username) / "haoke_state.json", int, cache_filename="haoke_cache.json")

TASK_TYPE_MAP = {
    10: "签到", 20: "资料", 25: "链接", 30: "作业",
    35: "写作", 40: "测验", 45: "问卷", 50: "讨论",
    60: "考试", 70: "通知", 80: "线下活动",
}

TASK_TYPE_TO_ITEM_TYPE = {
    10: "checkin",
    20: "material",
    25: "material",
    30: "assignment",
    35: "assignment",
    40: "quiz",
    45: "quiz",
    50: "other",
    60: "exam",
    70: "notice",
    80: "other",
}

RETENTION_DAYS = 30
HAOKE_PAGE_SIZE = 200
HAOKE_MAX_PAGES = 10
KEY_FILE = DATA_DIR / ".encryption_key"

# In-memory token cache, keyed by username
_token_cache: dict[str, dict] = {}
HAOKE_CACHE_TTL_SECONDS = 30 * 60
_refresh_lock = threading.Lock()
_scan_meta_local = threading.local()
_pending_bg_local = threading.local()
_AUTH_ERROR_CODES = {401, 403, 10001, 10002, 20001, 20002, 40001, "401", "403", "10001", "10002"}
_AUTH_ERROR_KEYWORDS = ("token", "登录", "过期", "失效", "未授权", "unauthorized", "expired", "认证失败")


class HaokeAuthError(Exception):
    """Raised when Haoke API rejects or expires the bearer token."""


class HaokeApiError(Exception):
    """Raised when Haoke API returns a non-auth error or fails over network."""


class _HaokeCourseSchemaError(SchemaAnomalyError):
    """Per-course structural schema error (escalates to full schema_anomaly if no course succeeds)."""


class _IncompleteCourses(HaokeApiError):
    def __init__(
        self,
        items,
        verified_ids,
        verified_names,
        failed_courses,
        *,
        expected_scope_count: int | None = None,
        confirmed_scopes: list[dict] | None = None,
        unconfirmed_scopes: list[dict] | None = None,
    ):
        super().__init__("好课部分课程同步失败")
        self.items = items
        self.verified_ids = verified_ids
        self.verified_names = verified_names
        self.failed_courses = failed_courses
        self.expected_scope_count = expected_scope_count
        self.confirmed_scopes = list(confirmed_scopes or [])
        self.unconfirmed_scopes = list(unconfirmed_scopes or [])

    def preserve_unseen(self, item):
        if item.get("course_id"):
            return item["course_id"] not in self.verified_ids
        return item.get("course") not in self.verified_names


def _parse_json_response(response, *, context: str) -> dict:
    """Validate an HTTP 200 response as JSON via sync_credibility, raising SchemaAnomalyError on anomalies."""
    raw_text = getattr(response, "text", None)
    raw_content = getattr(response, "content", None)
    raw_headers = getattr(response, "headers", None)
    content_type = raw_headers.get("Content-Type") if isinstance(raw_headers, Mapping) else None
    body = (
        raw_text
        if isinstance(raw_text, (str, bytes))
        else (raw_content if isinstance(raw_content, (str, bytes)) else None)
    )
    if body is not None:
        anomaly = sync_credibility.classify_http_200_anomaly(
            body,
            expected_kind="json",
            content_type=content_type,
        )
        if anomaly is not None:
            raise SchemaAnomalyError(
                anomaly.message,
                code=anomaly.anomaly_code,
                anomaly_code=anomaly.anomaly_code,
                detail=f"{context}: {anomaly.detail or anomaly.anomaly_code}",
            )
        decoded = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
        data = json.loads(decoded.lstrip("\ufeff"))
    else:
        try:
            data = response.json()
        except Exception as exc:
            raise SchemaAnomalyError(
                "好课接口返回非 JSON 响应，已保留上次数据",
                code="invalid_json_payload",
                anomaly_code="invalid_json_payload",
                detail=f"{context}: {exc}",
            ) from exc
    if not isinstance(data, dict):
        raise SchemaAnomalyError(
            "好课接口数据结构异常，已保留上次数据",
            code="unexpected_json_root",
            anomaly_code="unexpected_json_root",
            detail=f"{context}: root is {type(data).__name__}",
        )
    return data


def _safe_int(*values) -> int | None:
    for val in values:
        if val is None or isinstance(val, bool):
            continue
        try:
            num = int(val)
            if num >= 0:
                return num
        except (TypeError, ValueError):
            continue
    return None


def _truthy_flag(*values) -> bool:
    for val in values:
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"):
            return True
    return False


def _is_auth_error(code=None, message: str = "", http_status: int | None = None) -> bool:
    if http_status in (401, 403):
        return True
    if code in _AUTH_ERROR_CODES:
        return True
    msg_lower = str(message or "").lower()
    return any(kw in msg_lower for kw in _AUTH_ERROR_KEYWORDS)

# ---- Fernet key management for local password encryption ----


def _get_or_create_key():
    """Load or generate a Fernet key for local password encryption (shared across accounts)."""
    return load_or_create_bytes(KEY_FILE, Fernet.generate_key)


def _encrypt_password_local(plain: str) -> str:
    """Encrypt password for local storage using Fernet."""
    f = Fernet(_get_or_create_key())
    return f.encrypt(plain.encode()).decode()


def _decrypt_password_local(cipher: str) -> str:
    """Decrypt locally stored password using Fernet."""
    f = Fernet(_get_or_create_key())
    return f.decrypt(cipher.encode()).decode()


# ---- AES-ECB encryption for network transmission ----


def _encrypt_password_aes(plain: str, key_b64: str) -> str:
    """Encrypt password with AES-256-ECB using the server-provided key."""
    key = base64.b64decode(key_b64)
    cipher = AES.new(key, AES.MODE_ECB)
    encrypted = cipher.encrypt(pad(plain.encode(), 16))
    return base64.b64encode(encrypted).decode()


# ---- Credentials management ----


def has_credentials(username: str) -> bool:
    """Check if haoke credentials are configured."""
    config_file = user_dir(username) / "config.json"
    config = read_json_file(config_file, {})
    return bool(config.get("haoke_username") and config.get("haoke_password_encrypted"))


def save_credentials(username: str, haoke_username: str, password: str):
    """Save encrypted haoke credentials."""
    config_file = user_dir(username) / "config.json"
    enc = _encrypt_password_local(password)
    clean_user = haoke_username.strip()
    def update(config):
        config["haoke_username"] = clean_user
        config["haoke_password_encrypted"] = enc
        config["haoke_connection_revision"] = int(config.get("haoke_connection_revision", 0)) + 1
        return config
    with auth.account_operation(username):
        locked_json_update(config_file, {}, update)
        _token_cache.pop(username, None)


def clear_credentials(username: str):
    """Disconnect without deleting the last trusted assignment cache."""
    config_file = user_dir(username) / "config.json"
    def update(config):
        config.pop("haoke_username", None)
        config.pop("haoke_password_encrypted", None)
        config["haoke_connection_revision"] = int(config.get("haoke_connection_revision", 0)) + 1
        return config
    with auth.account_operation(username):
        locked_json_update(config_file, {}, update)
        _token_cache.pop(username, None)


def _get_credentials(username: str):
    """Get decrypted haoke credentials."""
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return None, None
    try:
        config = read_json_file(config_file, {})
        haoke_username = config.get("haoke_username")
        enc_pwd = config.get("haoke_password_encrypted")
        if haoke_username and enc_pwd:
            return haoke_username, _decrypt_password_local(enc_pwd)
    except Exception:
        pass
    return None, None


def _connection_revision(username):
    return read_json_file(user_dir(username) / "config.json", {}).get("haoke_connection_revision", 0)


# ---- Token management ----


def _login(haoke_username: str, password: str) -> str | None:
    """Return a token, or None for rejected credentials. Raise on temporary/schema failure."""
    try:
        with requests.Session() as session:
            session.headers.update({
                "__tenant__": "tongji",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            })
            response = session.post(
                f"{BASE_URL}/api/auth/getRsaKey",
                json={"encType": "aes", "requestId": str(uuid.uuid4())}, timeout=15,
            )
            if response.status_code != 200:
                raise HaokeApiError(f"好课登录服务暂不可用 (HTTP {response.status_code})")
            key = _parse_json_response(response, context="getRsaKey")
            if key.get("code") != 200:
                raise HaokeApiError("好课登录密钥获取失败")
            key_data = key.get("data")
            if not isinstance(key_data, dict) or not key_data.get("key") or not key_data.get("keyId"):
                raise SchemaAnomalyError(
                    "好课登录密钥响应结构异常，已保留上次数据",
                    code="schema_missing_login_key",
                    anomaly_code="schema_missing_login_key",
                )
            encrypted = _encrypt_password_aes(password, key_data["key"])
            response = session.post(
                f"{BASE_URL}/api/auth/userNoLogin",
                json={
                    "autoLogin": False,
                    "tenantId": TENANT_ID,
                    "userNo": haoke_username,
                    "userPassword": encrypted,
                    "keyId": key_data["keyId"],
                    "deviceType": "pc",
                    "encType": "aes",
                    "requestId": str(uuid.uuid4()),
                },
                timeout=15,
            )
            if response.status_code in (401, 403):
                return None
            if response.status_code != 200:
                raise HaokeApiError(f"好课登录服务暂不可用 (HTTP {response.status_code})")
            result = _parse_json_response(response, context="userNoLogin")
            if result.get("code") != 200:
                message = str(result.get("message") or "")
                if _is_auth_error(code=result.get("code")) or any(
                    word in message for word in ("密码", "账号不存在", "用户不存在", "用户名")
                ):
                    return None
                raise HaokeApiError("好课登录服务返回异常")
            data_obj = result.get("data")
            token = (data_obj.get("token") if isinstance(data_obj, dict) else None) or session.cookies.get("haoke-token")
            if not token:
                raise SchemaAnomalyError(
                    "好课登录响应缺少会话字段，已保留上次数据",
                    code="schema_missing_token",
                    anomaly_code="schema_missing_token",
                )
            return token
    except (SchemaAnomalyError, HaokeApiError):
        raise
    except (requests.RequestException, TypeError, AttributeError, ValueError, KeyError) as exc:
        raise HaokeApiError("好课登录服务返回异常") from exc


def _get_token(username: str) -> str | None:
    """Get a valid token, refreshing if necessary (2 hour cache)."""
    cache = _token_cache.get(username, {})
    identity = auth.session_identity(username)
    revision = _connection_revision(username)

    # Check cache
    if cache.get("token") and cache.get("expires_at") and cache.get('identity') == identity and cache.get('revision') == revision:
        if datetime.now(CST) < cache["expires_at"]:
            return cache["token"]

    # Need to login
    haoke_username, password = _get_credentials(username)
    if not haoke_username or not password:
        return None

    token = _login(haoke_username, password)
    if token:
        with auth.account_write(username):
            if auth.session_identity(username) != identity or _connection_revision(username) != revision:
                raise auth.AccountIdentityChanged("好课连接已变更")
            _token_cache[username] = {"token": token, "expires_at": datetime.now(CST) + timedelta(hours=2), 'identity': identity, 'revision': revision}
        return token

    return None


# ---- Todo fetching ----


def _merge_retained_items(
    fresh_items: list[dict],
    old_items: list[dict],
    *,
    local_states: dict | None = None,
    now: datetime | None = None,
    retention_days: int = RETENTION_DAYS,
    preserve_unseen=None,
    return_report: bool = False,
):
    """Retain previously cached unfinished items within retention_days via shared helper."""
    original_ids = {}
    for group in (old_items or (), fresh_items or ()):
        for item in group:
            if isinstance(item, dict) and item.get("id") is not None:
                original_ids[str(item["id"])] = item["id"]

    merged, report = merge_platform_items_with_retention(
        old_items,
        fresh_items or [],
        local_states,
        now if now is not None else now_shanghai(),
        retention_days=retention_days,
        preserve_unseen=preserve_unseen,
        return_report=True,
    )
    for item in merged:
        raw_id = item.get("id")
        if raw_id in original_ids:
            item["id"] = original_ids[raw_id]

    merged.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))
    if return_report:
        return merged, report
    return merged


def _resolve_haoke_attempt(attempt_seq: int | None, attempt_started_at: str | None) -> tuple[int, str]:
    import http_sync

    if attempt_seq is not None:
        if attempt_started_at is not None:
            return int(attempt_seq), attempt_started_at
        _, fallback_started = platform_sync.begin_sync_attempt()
        return int(attempt_seq), fallback_started
    active = http_sync.current_sync_attempt()
    if active is not None:
        return int(active[0]), active[1]
    return platform_sync.begin_sync_attempt()


def _scopes_from_items(items: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for item in items or ():
        if not isinstance(item, dict):
            continue
        cid = str(item.get("course_id") or item.get("course") or "").strip()
        cname = str(item.get("course") or cid).strip()
        if cid and cid not in seen:
            seen[cid] = SyncScope(id=cid, name=cname or cid, status="confirmed").to_dict()
    return list(seen.values())


def fetch_haoke_todos(
    username: str,
    publish: bool = True,
    *,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
) -> dict:
    """Fetch todo items from haoke platform.

    Returns: {ok, data, cached, need_setup, error, ...}
    """
    import http_sync

    if not publish:
        _pending_bg_local.value = None

    if not has_credentials(username):
        return {"ok": False, "error": "请先设置好课平台账号密码", "data": [], "need_setup": True}

    u_dir = user_dir(username)
    cache_file = u_dir / "haoke_cache.json"
    initial_identity = http_sync.get_account_identity(username)
    initial_revision = _connection_revision(username)
    seq, started_at = _resolve_haoke_attempt(attempt_seq, attempt_started_at)
    auth_ident = auth.session_identity(username)
    expected_identity = initial_identity if (initial_identity is not None and initial_identity == auth_ident) else None

    def _revision_check() -> bool:
        if initial_identity is not None and http_sync.get_account_identity(username) != initial_identity:
            return False
        return has_credentials(username) and _connection_revision(username) == initial_revision

    def _finalize(outcome: SyncOutcome, write_cache_fn=None) -> dict | None:
        if publish:
            return platform_sync.commit_sync_writeback(
                username,
                "haoke",
                attempt_seq=seq,
                attempt_started_at=started_at,
                outcome=outcome,
                write_cache_fn=write_cache_fn,
                expected_identity=expected_identity,
                revision_check=_revision_check,
                base_dir=u_dir,
            )
        _pending_bg_local.value = (outcome, write_cache_fn)
        return None

    try:
        token = _get_token(username)
    except SchemaAnomalyError as exc:
        err_msg = str(exc) or "好课登录接口返回结构异常，已保留上次数据"
        outcome = SyncOutcome(
            platform="haoke",
            sync_state="schema_anomaly",
            has_cache=cache_file.exists(),
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            error_code=exc.anomaly_code,
            error_message=err_msg,
            anomaly_code=exc.anomaly_code,
            anomaly_message=err_msg,
        )
        _finalize(outcome)
        fallback = _fallback_cache(username)
        fallback.update(
            code=exc.anomaly_code,
            sync_state="schema_anomaly",
            schema_anomaly=True,
            error=err_msg,
        )
        return fallback
    except HaokeApiError:
        err_msg = "好课登录服务暂不可用，已保留上次数据"
        outcome = SyncOutcome(
            platform="haoke",
            sync_state="transient_failure",
            has_cache=cache_file.exists(),
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            error_code="upstream_unavailable",
            error_message=err_msg,
        )
        _finalize(outcome)
        return _fallback_cache(username)

    if not token:
        err_msg = "好课平台登录失败，请检查账号密码"
        outcome = SyncOutcome(
            platform="haoke",
            sync_state="auth_expired",
            has_cache=cache_file.exists(),
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            error_code="needs_reauth",
            error_message=err_msg,
            needs_reauth=True,
        )
        _finalize(outcome)
        fallback = _fallback_cache(username)
        fallback.update(
            ok=False,
            code="needs_reauth",
            needs_reauth=True,
            sync_state="auth_expired",
            error=err_msg,
        )
        return fallback

    old_items = read_json_file(cache_file, []) if cache_file.exists() else []
    if not isinstance(old_items, list):
        old_items = []

    try:
        _scan_meta_local.value = None
        try:
            items = _fetch_all_todos(token)
        except HaokeAuthError:
            logger.info("Haoke token rejected, retrying once after re-login")
            with auth.account_write(username):
                if _token_cache.get(username, {}).get("token") == token:
                    _token_cache.pop(username, None)
            new_token = _get_token(username)
            if not new_token:
                err_msg = "好课登录态已失效，自动重登失败，请重新配置账号密码"
                outcome = SyncOutcome(
                    platform="haoke",
                    sync_state="auth_expired",
                    has_cache=cache_file.exists(),
                    scope_kind="course",
                    directory_confirmed=False,
                    expected_scope_count=None,
                    error_code="needs_reauth",
                    error_message=err_msg,
                    needs_reauth=True,
                )
                _finalize(outcome)
                fallback = _fallback_cache(username)
                fallback.update(
                    code="needs_reauth",
                    needs_reauth=True,
                    sync_state="auth_expired",
                    error=err_msg,
                )
                return fallback
            _scan_meta_local.value = None
            items = _fetch_all_todos(new_token)

        scan_meta = getattr(_scan_meta_local, "value", None)
        if isinstance(scan_meta, dict) and _fetch_all_todos is _ORIG_FETCH_ALL_TODOS:
            confirmed_scopes = list(scan_meta.get("confirmed_scopes") or [])
            expected_scope_count = scan_meta.get("expected_scope_count")
            directory_confirmed = bool(scan_meta.get("directory_confirmed", True))
        else:
            confirmed_scopes = _scopes_from_items(items)
            expected_scope_count = len(confirmed_scopes)
            directory_confirmed = True

        sync_state = "complete_success" if items else "complete_empty"
        outcome = SyncOutcome(
            platform="haoke",
            sync_state=sync_state,
            has_cache=True,
            scope_kind="course",
            directory_confirmed=directory_confirmed,
            expected_scope_count=expected_scope_count,
            confirmed_scopes=confirmed_scopes,
        )
        merged_holder: dict = {}

        def _write_complete_cache():
            cur_old = read_json_file(cache_file, []) if cache_file.exists() else []
            if not isinstance(cur_old, list):
                cur_old = []
            local_states = state_to_retention_map(load_state(username))
            merged, report = _merge_retained_items(
                items, cur_old, local_states=local_states, return_report=True,
            )
            write_json_file(cache_file, merged)
            outcome.item_counts = report.to_dict()
            merged_holder["merged"] = merged
            return merged

        if publish:
            commit_res = _finalize(outcome, write_cache_fn=_write_complete_cache)
            if not commit_res["committed"]:
                return {
                    "ok": False,
                    "committed": False,
                    "reason": commit_res["reason"],
                    "data": [],
                    "cached": True,
                }
            return {
                "ok": True,
                "data": merged_holder["merged"],
                "cached": False,
                "sync_state": outcome.sync_state,
            }

        local_states = state_to_retention_map(load_state(username))
        preview_merged, preview_report = _merge_retained_items(
            items, old_items, local_states=local_states, return_report=True,
        )
        outcome.item_counts = preview_report.to_dict()
        _finalize(outcome, write_cache_fn=_write_complete_cache)
        return {
            "ok": True,
            "data": preview_merged,
            "cached": False,
            "sync_state": outcome.sync_state,
        }

    except _IncompleteCourses as exc:
        failed_names = [str(c) for c in (exc.failed_courses or []) if c]
        err_msg = (
            f"好课部分课程同步失败（{'、'.join(failed_names[:5])}），已保留上次数据"
            if failed_names
            else "好课部分课程同步失败，已保留上次数据"
        )
        if not exc.verified_ids:
            outcome = SyncOutcome(
                platform="haoke",
                sync_state="transient_failure",
                has_cache=cache_file.exists(),
                scope_kind="course",
                directory_confirmed=True,
                expected_scope_count=exc.expected_scope_count,
                confirmed_scopes=[],
                unconfirmed_scopes=exc.unconfirmed_scopes or failed_names,
                error_code="sync_incomplete",
                error_message=err_msg,
            )
            _finalize(outcome)
            return _fallback_cache(username) | {
                "sync_complete": False,
                "failed_courses": failed_names,
                "sync_state": "transient_failure",
                "error": err_msg,
            }

        outcome = SyncOutcome(
            platform="haoke",
            sync_state="partial_success",
            has_cache=True,
            scope_kind="course",
            directory_confirmed=True,
            expected_scope_count=exc.expected_scope_count,
            confirmed_scopes=exc.confirmed_scopes,
            unconfirmed_scopes=exc.unconfirmed_scopes or failed_names,
            error_code="sync_incomplete",
            error_message=err_msg,
        )
        merged_holder = {}
        partial_items = list(exc.items)
        preserve_fn = exc.preserve_unseen

        def _write_partial_cache():
            cur_old = read_json_file(cache_file, []) if cache_file.exists() else []
            if not isinstance(cur_old, list):
                cur_old = []
            merged, report = _merge_retained_items(
                partial_items,
                cur_old,
                local_states=state_to_retention_map(load_state(username)),
                preserve_unseen=preserve_fn,
                return_report=True,
            )
            write_json_file(cache_file, merged)
            outcome.item_counts = report.to_dict()
            merged_holder["merged"] = merged
            return merged

        if publish:
            commit_res = _finalize(outcome, write_cache_fn=_write_partial_cache)
            if not commit_res["committed"]:
                return {
                    "ok": False,
                    "committed": False,
                    "reason": commit_res["reason"],
                    "data": [],
                    "cached": True,
                }
            return {
                "ok": True,
                "data": merged_holder["merged"],
                "cached": False,
                "sync_complete": False,
                "partial": True,
                "failed_courses": failed_names,
                "sync_state": "partial_success",
                "error": err_msg,
            }

        preview_merged, preview_report = _merge_retained_items(
            exc.items,
            old_items,
            local_states=state_to_retention_map(load_state(username)),
            preserve_unseen=exc.preserve_unseen,
            return_report=True,
        )
        outcome.item_counts = preview_report.to_dict()
        _finalize(outcome, write_cache_fn=_write_partial_cache)
        return {
            "ok": True,
            "data": preview_merged,
            "cached": False,
            "sync_complete": False,
            "partial": True,
            "failed_courses": failed_names,
            "sync_state": "partial_success",
            "error": err_msg,
        }
    except SchemaAnomalyError as exc:
        logger.warning("Haoke schema anomaly (%s)", exc.anomaly_code)
        err_msg = str(exc) or "好课数据结构异常，已保留上次数据"
        outcome = SyncOutcome(
            platform="haoke",
            sync_state="schema_anomaly",
            has_cache=cache_file.exists(),
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            error_code=exc.anomaly_code,
            error_message=err_msg,
            anomaly_code=exc.anomaly_code,
            anomaly_message=err_msg,
        )
        _finalize(outcome)
        fallback = _fallback_cache(username)
        fallback.update(
            code=exc.anomaly_code,
            sync_state="schema_anomaly",
            schema_anomaly=True,
            error=err_msg,
        )
        return fallback
    except HaokeAuthError:
        logger.warning("Haoke auth failed after retry")
        err_msg = "好课登录态已失效，请重新配置账号密码"
        outcome = SyncOutcome(
            platform="haoke",
            sync_state="auth_expired",
            has_cache=cache_file.exists(),
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            error_code="needs_reauth",
            error_message=err_msg,
            needs_reauth=True,
        )
        _finalize(outcome)
        fallback = _fallback_cache(username)
        fallback.update(
            code="needs_reauth",
            needs_reauth=True,
            sync_state="auth_expired",
            error=err_msg,
        )
        return fallback
    except auth.AccountIdentityChanged:
        raise
    except Exception as exc:
        logger.warning("Haoke todo fetch failed (%s)", type(exc).__name__)
        err_msg = "好课刷新失败，已保留上次数据"
        err_code = "upstream_timeout" if isinstance(exc, requests.Timeout) else "sync_failed"
        outcome = SyncOutcome(
            platform="haoke",
            sync_state="transient_failure",
            has_cache=cache_file.exists(),
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            error_code=err_code,
            error_message=err_msg,
        )
        _finalize(outcome)
        return _fallback_cache(username)


_ORIG_FETCH_HAOKE_TODOS = fetch_haoke_todos


def _fetch_my_courses(token: str, session: requests.Session | None = None) -> list[dict]:
    """Fetch the user's enrolled courses with classId and instanceId.

    Fail-closed: raises HaokeAuthError on auth failure and HaokeApiError on any
    HTTP/API/network error rather than returning [] and overwriting valid cache.
    """
    headers = {
        "__tenant__": "tongji",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "Mozilla/5.0",
    }
    try:
        if session is not None:
            r = session.post(
                f"{BASE_URL}/api/teach/instance/listMyClass",
                json={"requestId": str(uuid.uuid4())},
                headers=headers,
                timeout=15,
            )
        else:
            r = requests.post(
                f"{BASE_URL}/api/teach/instance/listMyClass",
                json={"requestId": str(uuid.uuid4())},
                headers=headers,
                timeout=15,
            )
    except Exception as e:
        logger.warning(f"listMyClass error: {e}")
        raise HaokeApiError(f"listMyClass network error: {e}") from e

    http_status = getattr(r, "status_code", 200)
    if http_status in (401, 403):
        raise HaokeAuthError(f"listMyClass auth error: HTTP {http_status}")
    if http_status and http_status >= 400:
        raise HaokeApiError(f"listMyClass HTTP error: {http_status}")

    data = _parse_json_response(r, context="listMyClass")

    code = data.get("code")
    msg = data.get("message") or data.get("msg") or ""
    if code == 200:
        payload = data.get("data")
        if not isinstance(payload, dict) or not isinstance(payload.get("teachClassResponseList"), list):
            raise SchemaAnomalyError(
                "好课课程列表结构异常，已保留上次数据",
                code="schema_missing_teach_class_list",
                anomaly_code="schema_missing_teach_class_list",
            )
        courses = payload["teachClassResponseList"]
        if courses:
            anomaly = sync_credibility.validate_non_empty_records_schema(
                courses,
                [("classId", "instanceId")],
                entity_name="courses",
            )
            if anomaly is not None:
                raise SchemaAnomalyError(
                    anomaly.message,
                    code=anomaly.anomaly_code,
                    anomaly_code=anomaly.anomaly_code,
                    detail=anomaly.detail,
                )
        logger.info("Fetched %s courses from haoke", len(courses))
        return courses

    if _is_auth_error(code=code, message=msg, http_status=http_status):
        raise HaokeAuthError(f"listMyClass auth failed: code={code} message={msg}")

    logger.warning("listMyClass failed: code=%s", code)
    raise HaokeApiError(f"listMyClass failed: code={code} message={msg}")


def _task_rows_with_meta(response, endpoint: str) -> tuple[list[dict], dict]:
    if response.status_code in (401, 403):
        raise HaokeAuthError(f"{endpoint} HTTP {response.status_code}")
    if response.status_code != 200:
        raise HaokeApiError(f"{endpoint} HTTP {response.status_code}")
    data = _parse_json_response(response, context=endpoint)
    if data.get("code") != 200:
        if _is_auth_error(code=data.get("code"), message=data.get("message", "")):
            raise HaokeAuthError(f"{endpoint} auth rejected")
        raise HaokeApiError(f"{endpoint} request failed")
    payload = data.get("data")
    if not isinstance(payload, dict):
        raise _HaokeCourseSchemaError(
            f"好课 {endpoint} 数据结构缺失，已保留上次数据",
            code="schema_missing_task_data",
            anomaly_code="schema_missing_task_data",
        )
    if endpoint == "listUnitTask":
        rows = [
            task for chapter in _required_rows(payload, "chapterList")
            for lecture in _required_rows(chapter, "lectureList")
            for task in _required_rows(lecture, "taskList")
        ]
    else:
        rows = _required_rows(payload, "rowList")

    if rows:
        anomaly = sync_credibility.validate_non_empty_records_schema(
            rows,
            [("taskId",)],
            entity_name=f"{endpoint}.rowList",
        )
        if anomaly is not None:
            raise SchemaAnomalyError(
                anomaly.message,
                code=anomaly.anomaly_code,
                anomaly_code=anomaly.anomaly_code,
                detail=anomaly.detail,
            )
        if any(not isinstance(row, dict) or not row.get("taskId") for row in rows):
            raise SchemaAnomalyError(
                "好课任务列表存在缺失 taskId 的记录，已保留上次数据",
                code="schema_missing_required_fields",
                anomaly_code="schema_missing_required_fields",
                detail=f"{endpoint}: task missing taskId",
            )
    return rows, payload


def _task_rows(response, endpoint):
    rows, _ = _task_rows_with_meta(response, endpoint)
    return rows


def _required_rows(payload, key):
    if not isinstance(payload, dict):
        raise _HaokeCourseSchemaError(
            f"好课数据结构异常（缺少 {key}），已保留上次数据",
            code=f"schema_missing_{key}",
            anomaly_code=f"schema_missing_{key}",
        )
    rows = payload.get(key)
    if not isinstance(rows, list):
        raise _HaokeCourseSchemaError(
            f"好课数据结构异常（缺少 {key}），已保留上次数据",
            code=f"schema_missing_{key}",
            anomaly_code=f"schema_missing_{key}",
        )
    return rows


def _fetch_endpoint_rows(session: requests.Session, endpoint: str, body: dict) -> list[dict]:
    """Fetch all pages for a single course endpoint up to HAOKE_MAX_PAGES."""
    if endpoint == "listUnitTask":
        response = session.post(
            f"{BASE_URL}/api/learn/task/{endpoint}",
            json={**body, "requestId": str(uuid.uuid4())},
            timeout=20,
        )
        rows, _ = _task_rows_with_meta(response, endpoint)
        return rows

    page_no = 1
    page_size = int((body.get("page") or {}).get("pageSize") or HAOKE_PAGE_SIZE)
    collected: list[dict] = []
    while True:
        req_body = {
            **body,
            "page": {"pageNo": page_no, "pageSize": page_size},
            "requestId": str(uuid.uuid4()),
        }
        response = session.post(
            f"{BASE_URL}/api/learn/task/{endpoint}",
            json=req_body,
            timeout=20,
        )
        rows, payload = _task_rows_with_meta(response, endpoint)
        collected.extend(rows)

        page_meta = payload.get("page") if isinstance(payload.get("page"), dict) else {}
        has_next = _truthy_flag(
            payload.get("hasNext"),
            payload.get("hasMore"),
            page_meta.get("hasNext"),
            page_meta.get("hasMore"),
        )
        total_pages = _safe_int(
            payload.get("pages"),
            payload.get("totalPages"),
            payload.get("totalPage"),
            page_meta.get("pages"),
            page_meta.get("totalPages"),
        )
        total_items = _safe_int(
            payload.get("total"),
            payload.get("totalCount"),
            payload.get("totalElements"),
            page_meta.get("total"),
            page_meta.get("totalCount"),
        )
        need_more = (
            has_next
            or (total_pages is not None and page_no < total_pages)
            or (total_items is not None and len(collected) < total_items and len(rows) > 0)
            or (total_pages is None and total_items is None and not has_next and len(rows) >= page_size)
        )
        if not need_more:
            return collected
        if page_no >= HAOKE_MAX_PAGES:
            raise HaokeApiError(f"{endpoint} exceeded max pagination depth ({HAOKE_MAX_PAGES})")
        page_no += 1


def _fetch_all_todos(token: str) -> list[dict]:
    """Scan each enrolled course and distinguish failed scans from empty ones."""
    with requests.Session() as session:
        session.headers.update({
            "__tenant__": "tongji",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "Mozilla/5.0",
        })
        courses = _fetch_my_courses(token, session=session)
        items = {}
        verified_ids, verified_names, failed_names = set(), set(), set()
        failed_courses = []
        confirmed_scopes: list[dict] = []
        unconfirmed_scopes: list[dict] = []
        first_course_schema_exc: SchemaAnomalyError | None = None
        all_failed_were_schema = True
        now = datetime.now(CST)
        for course in courses:
            class_id = course.get("classId")
            instance_id = course.get("instanceId")
            name = course.get("instanceName") or course.get("className") or ""
            course_id = str(class_id or instance_id or "")
            sources = []
            if class_id:
                body = {"classId": class_id, "page": {"pageNo": 1, "pageSize": HAOKE_PAGE_SIZE}}
                sources.extend((("listTask", body), ("listEasyTask", body)))
            if instance_id:
                sources.append(("listUnitTask", {"instanceId": instance_id}))

            complete = bool(sources)
            course_items = {}
            course_err_code = "missing_course_ids" if not sources else None
            course_err_reason = "课程缺少有效标识" if not sources else None
            course_had_schema = False
            for endpoint, body in sources:
                try:
                    for task in _fetch_endpoint_rows(session, endpoint, body):
                        raw_id = task.get("taskId")
                        if not raw_id:
                            raise SchemaAnomalyError(
                                "好课任务记录缺少 taskId 字段，已保留上次数据",
                                code="schema_missing_required_fields",
                                anomaly_code="schema_missing_required_fields",
                            )
                        if raw_id in items or raw_id in course_items:
                            continue
                        item = _normalize_task(task, name, now=now)
                        if item is not None:
                            course_items[raw_id] = {**item, "course_id": course_id}
                except HaokeAuthError:
                    raise
                except _HaokeCourseSchemaError as exc:
                    complete = False
                    course_had_schema = True
                    if first_course_schema_exc is None:
                        first_course_schema_exc = exc
                    course_err_code = exc.anomaly_code
                    course_err_reason = str(exc)
                    logger.warning("Haoke course schema anomaly: endpoint=%s code=%s", endpoint, exc.anomaly_code)
                except SchemaAnomalyError:
                    raise
                except (HaokeApiError, requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as exc:
                    complete = False
                    all_failed_were_schema = False
                    course_err_code = (
                        "upstream_timeout"
                        if isinstance(exc, requests.Timeout)
                        else ("pagination_limit_exceeded" if "pagination" in str(exc).lower() else "course_fetch_failed")
                    )
                    course_err_reason = str(exc) or f"{endpoint} 请求失败"
                    logger.warning("Haoke course endpoint failed: endpoint=%s error_type=%s", endpoint, type(exc).__name__)
            if complete:
                items.update(course_items)
                verified_ids.add(course_id)
                if name:
                    verified_names.add(name)
                confirmed_scopes.append(
                    SyncScope(id=course_id or name, name=name or course_id, status="confirmed").to_dict()
                )
            else:
                if not course_had_schema:
                    all_failed_were_schema = False
                failed_names.add(name)
                display_name = name or course_id or "未知课程"
                failed_courses.append(display_name)
                unconfirmed_scopes.append(
                    SyncScope(
                        id=course_id or display_name,
                        name=display_name,
                        status="unconfirmed",
                        reason=course_err_reason,
                        error_code=course_err_code,
                    ).to_dict()
                )

    rows = sorted(items.values(), key=lambda item: (not item["due_ts"], item["due_ts"] or ""))
    if failed_courses:
        if not verified_ids and all_failed_were_schema and first_course_schema_exc is not None:
            raise first_course_schema_exc
        raise _IncompleteCourses(
            rows,
            verified_ids,
            verified_names - failed_names,
            failed_courses,
            expected_scope_count=len(courses),
            confirmed_scopes=confirmed_scopes,
            unconfirmed_scopes=unconfirmed_scopes,
        )
    _scan_meta_local.value = {
        "directory_confirmed": True,
        "expected_scope_count": len(courses),
        "confirmed_scopes": confirmed_scopes,
    }
    return rows


_ORIG_FETCH_ALL_TODOS = _fetch_all_todos


def _infer_item_type(raw_type, type_name: str) -> str:
    if isinstance(raw_type, int) and raw_type in TASK_TYPE_TO_ITEM_TYPE:
        return TASK_TYPE_TO_ITEM_TYPE[raw_type]
    if isinstance(raw_type, str) and raw_type.strip().isdigit():
        num = int(raw_type.strip())
        if num in TASK_TYPE_TO_ITEM_TYPE:
            return TASK_TYPE_TO_ITEM_TYPE[num]
    label = str(type_name or "").lower()
    if any(k in label for k in ("作业", "写作", "assignment", "homework")):
        return "assignment"
    if any(k in label for k in ("测验", "问卷", "测试", "quiz")):
        return "quiz"
    if any(k in label for k in ("考试", "exam")):
        return "exam"
    if any(k in label for k in ("签到", "考勤", "checkin")):
        return "checkin"
    if any(k in label for k in ("资料", "课件", "链接", "视频", "学习", "material")):
        return "material"
    if any(k in label for k in ("通知", "公告", "notice")):
        return "notice"
    return "other"


def _parse_remote_status(raw: dict) -> str:
    """Map raw Haoke task completion/submission fields to canonical remote_status."""
    for bool_field in ("isFinish", "isFinished", "isSubmit", "isSubmitted", "completed", "submitted"):
        if bool_field in raw and raw[bool_field] is not None:
            val = raw[bool_field]
            if isinstance(val, bool):
                return "submitted" if val else "pending"
            if isinstance(val, int):
                return "submitted" if val != 0 else "pending"
            if isinstance(val, str):
                s = val.strip().lower()
                if s in ("true", "1", "yes"):
                    return "submitted"
                if s in ("false", "0", "no"):
                    return "pending"

    submitted_strings = {
        "submitted", "graded", "completed", "finished", "done", "pass", "passed",
        "已提交", "已完成", "已批改", "已批阅", "待批改", "已签到", "已阅读", "已观看", "已参与",
    }
    pending_strings = {
        "pending", "unsubmitted", "unfinished", "not_submitted", "returned", "rejected",
        "doing", "in_progress", "not_started", "未提交", "未完成", "待提交", "进行中", "已退回", "未开始",
    }

    for field in ("submitStatus", "finishStatus", "stuTaskStatus", "finishFlag", "submitFlag", "taskStatus", "status", "state"):
        if field not in raw or raw[field] is None:
            continue
        val = raw[field]
        if isinstance(val, bool):
            return "submitted" if val else "pending"
        if isinstance(val, int):
            if field in ("submitStatus", "finishStatus", "stuTaskStatus", "finishFlag", "submitFlag"):
                if val == 0:
                    return "pending"
                if val in (1, 2):
                    return "submitted"
                if val == 3:
                    return "pending"  # returned / redo
            continue
        if isinstance(val, str):
            key = val.strip().lower()
            if not key:
                continue
            if key in submitted_strings:
                return "submitted"
            if key in pending_strings:
                return "pending"
            if key.isdigit() and field in ("submitStatus", "finishStatus", "stuTaskStatus", "finishFlag", "submitFlag"):
                num = int(key)
                if num == 0 or num == 3:
                    return "pending"
                if num in (1, 2):
                    return "submitted"

    return "unknown"


def _normalize_task(raw: dict, course_name: str, now: datetime | None = None) -> dict | None:
    """Normalize a single haoke task into the unified todo format."""

    title = (
        raw.get("taskName")
        or raw.get("taskTitle")
        or raw.get("title")
        or raw.get("name")
        or raw.get("courseTaskName")
        or "未命名任务"
    )

    item_id = raw.get("taskId") or raw.get("id") or raw.get("courseTaskId") or abs(hash(str(raw))) % 1000000

    # Task type: numeric code from API → human readable + canonical item_type
    raw_type = raw.get("taskType")
    if isinstance(raw_type, int):
        type_name = TASK_TYPE_MAP.get(raw_type, f"任务({raw_type})")
    else:
        type_name = raw.get("taskTypeName") or raw.get("typeName") or "任务"
    item_type = _infer_item_type(raw_type, type_name)
    remote_status = _parse_remote_status(raw)

    # Due date — check endTime first (the actual field name)
    due_str = ""
    due_ts = None
    now_cst = now.astimezone(CST) if now and now.tzinfo else (now.replace(tzinfo=CST) if now else datetime.now(CST))
    retention_cutoff = now_cst - timedelta(days=RETENTION_DAYS)

    for date_field in ("endTime", "gmtEnd", "endDate", "dueDate", "deadline", "expireTime", "limitTime"):
        raw_date = raw.get(date_field)
        if raw_date:
            due_ts = _parse_date(raw_date)
            if due_ts:
                break

    if due_ts:
        # Year >= 9999 is a sentinel for "no deadline"
        if due_ts.year >= 9999:
            return None  # sentinel — no deadline
        if due_ts < retention_cutoff:
            return None  # expired beyond 30-day retention window
        if due_ts.hour == 0 and due_ts.minute == 0:
            due_str = due_ts.strftime("%m-%d")
        else:
            due_str = due_ts.strftime("%m-%d %H:%M")

    # URL
    url = ""
    instance_id = raw.get("instanceId") or ""
    task_id = raw.get("courseTaskId") or raw.get("taskId") or item_id
    if instance_id and task_id:
        url = f"{BASE_URL}/student/course/{instance_id}/home?taskId={task_id}"

    return {
        "id": item_id,
        "title": str(title),
        "course": str(course_name),
        "due_str": due_str,
        "due_ts": due_ts.isoformat() if due_ts else None,
        "type": type_name,
        "type_raw": str(raw_type),
        "item_type": item_type,
        "remote_status": remote_status,
        "url": url,
    }


def _parse_date(raw) -> datetime | None:
    """Parse a date/time value from the API into a CST datetime."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        # Unix timestamp (ms or seconds)
        if raw > 1e12:
            raw = raw / 1000
        dt = datetime.fromtimestamp(raw, tz=CST)
        return dt
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
        # Try ISO format
        try:
            # Handle various ISO formats
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CST)
            else:
                dt = dt.astimezone(CST)
            return dt
        except ValueError:
            pass
        # Try common formats
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"]:
            try:
                dt = datetime.strptime(raw, fmt)
                return dt.replace(tzinfo=CST)
            except ValueError:
                continue
    return None


# ---- Cache ----


def _cache_file(username: str):
    return user_dir(username) / "haoke_cache.json"


def get_cached_todos(username: str, now: float | None = None, *, sync_status: dict | None = None) -> dict | None:
    """Load cached haoke todos with freshness metadata, if cache exists."""
    with _refresh_lock:
        result = _get_cached_todos(username, now, sync_status=sync_status)
        if result is not None:
            result["refreshing"] = is_refreshing(username)
        return result


def _get_cached_todos(username: str, now: float | None = None, *, sync_status: dict | None = None) -> dict | None:
    cache_file = _cache_file(username)
    if not cache_file.exists():
        return None
    items = read_json_file(cache_file, [])
    fetched_at = cache_file.stat().st_mtime
    if now is None:
        now = time.time()
    stale = now - fetched_at > HAOKE_CACHE_TTL_SECONDS
    if not stale:
        if sync_status is None:
            sync_status = platform_sync.get(username, "haoke")
        if sync_status.get("sync_state") == "partial_success" or sync_status.get("data_state") == "partial":
            stale = True
    return {
        "ok": True,
        "data": items,
        "cached": True,
        "fetched_at": fetched_at,
        "stale": stale,
    }


def _outcome_from_fetch_dict(username: str, result: dict, cache_exists: bool) -> tuple[SyncOutcome, object]:
    """Convert a plain dict (e.g. from monkeypatched fetch_haoke_todos) into (SyncOutcome, write_cache_fn)."""
    needs_reauth = bool(result.get("needs_reauth") or result.get("code") == "needs_reauth")
    incomplete = result.get("sync_complete") is False or bool(result.get("partial"))
    is_complete = platform_sync.is_complete_result(result)
    failed_courses = [str(c) for c in (result.get("failed_courses") or []) if c]
    raw_state = result.get("sync_state")

    if needs_reauth:
        sync_state = "auth_expired"
    elif raw_state in sync_credibility.SYNC_STATE_SET:
        sync_state = str(raw_state)
    elif result.get("schema_anomaly") or sync_credibility._is_schema_error_code(result.get("code")):
        sync_state = "schema_anomaly"
    elif incomplete and not result.get("cached"):
        sync_state = "partial_success"
    elif is_complete:
        sync_state = "complete_success" if result.get("data") else "complete_empty"
    else:
        sync_state = "transient_failure"

    if result.get("error"):
        err_msg = result["error"]
    elif sync_state in sync_credibility.COMPLETE_SYNC_STATES:
        err_msg = None
    elif incomplete and failed_courses:
        err_msg = f"好课部分课程同步失败（{'、'.join(failed_courses[:5])}），已保留上次数据"
    elif incomplete:
        err_msg = "好课部分课程同步失败，已保留上次数据"
    else:
        err_msg = "好课刷新失败，已保留上次数据"

    err_code = (
        "needs_reauth"
        if sync_state == "auth_expired"
        else ("sync_incomplete" if incomplete else result.get("code"))
    )
    can_write = (
        sync_state in platform_sync.CACHE_WRITABLE_SYNC_STATES
        and bool(result.get("ok"))
        and not result.get("cached")
        and not needs_reauth
        and isinstance(result.get("data"), list)
    )
    items_to_save = list(result["data"]) if can_write else None
    outcome = SyncOutcome(
        platform="haoke",
        sync_state=sync_state,
        has_cache=True if can_write else cache_exists,
        scope_kind="course",
        directory_confirmed=True if (sync_state in platform_sync.CACHE_WRITABLE_SYNC_STATES or failed_courses) else False,
        expected_scope_count=None if not (sync_state in platform_sync.CACHE_WRITABLE_SYNC_STATES or failed_courses) else len(_scopes_from_items(items_to_save or [])) + len(failed_courses),
        confirmed_scopes=_scopes_from_items(items_to_save or []) if can_write else [],
        unconfirmed_scopes=failed_courses,
        item_counts={"total": len(items_to_save or [])} if can_write else {},
        error_code=err_code,
        error_message=err_msg,
        anomaly_code=err_code if sync_state == "schema_anomaly" else None,
        anomaly_message=err_msg if sync_state == "schema_anomaly" else None,
        needs_reauth=needs_reauth,
    )
    write_fn = (lambda: write_json_file(_cache_file(username), items_to_save)) if can_write else None
    return outcome, write_fn


def _run_background_refresh(
    username: str,
    initial_identity=None,
    revision=None,
    *,
    attempt_seq=None,
    attempt_started_at=None,
):
    import http_sync

    initial_identity = initial_identity or http_sync.get_account_identity(username)
    revision = _connection_revision(username) if revision is None else revision
    if initial_identity is None or not has_credentials(username):
        return
    seq, started_at = _resolve_haoke_attempt(attempt_seq, attempt_started_at)
    u_dir = user_dir(username)
    cache_file = u_dir / "haoke_cache.json"

    _pending_bg_local.value = None
    result = fetch_haoke_todos(username, publish=False)
    pending = getattr(_pending_bg_local, "value", None)
    _pending_bg_local.value = None

    if isinstance(pending, tuple) and len(pending) == 2 and fetch_haoke_todos is _ORIG_FETCH_HAOKE_TODOS:
        outcome, write_cache_fn = pending
    else:
        outcome, write_cache_fn = _outcome_from_fetch_dict(username, result or {}, cache_file.exists())

    auth_ident = auth.session_identity(username)
    expected_identity = initial_identity if (initial_identity is not None and initial_identity == auth_ident) else None

    def _revision_check() -> bool:
        if initial_identity is not None and http_sync.get_account_identity(username) != initial_identity:
            return False
        return has_credentials(username) and _connection_revision(username) == revision

    commit_res = platform_sync.commit_sync_writeback(
        username,
        "haoke",
        attempt_seq=seq,
        attempt_started_at=started_at,
        outcome=outcome,
        write_cache_fn=write_cache_fn,
        expected_identity=expected_identity,
        revision_check=_revision_check,
        base_dir=u_dir,
    )
    if not commit_res["committed"]:
        return {"ok": False, "committed": False, "reason": commit_res["reason"], "cached": True}
    return result


def start_background_refresh(username: str, *, retry_reauth=False) -> bool:
    import http_sync

    with auth.account_operation(username):
        identity = http_sync.get_account_identity(username)
        revision = _connection_revision(username)
    attempt_seq, attempt_started_at = platform_sync.begin_sync_attempt()
    return http_sync.submit_http_sync(
        username,
        "haoke",
        lambda: _run_background_refresh(username, identity, revision),
        is_connected_fn=has_credentials,
        write_check=lambda: _connection_revision(username) == revision,
        retry_reauth=retry_reauth,
        attempt_seq=attempt_seq,
        attempt_started_at=attempt_started_at,
    )


def is_refreshing(username: str) -> bool:
    import http_sync
    return http_sync.is_refreshing(username, "haoke")



def _fallback_cache(username: str) -> dict:
    """Return cached haoke data if available."""
    cache_file = user_dir(username) / "haoke_cache.json"
    if cache_file.exists():
        try:
            items = read_json_file(cache_file, [])
            return {"ok": True, "data": items, "cached": True}
        except Exception:
            pass
    return {"ok": False, "error": "无法获取好课数据，且无缓存数据", "data": []}


# ---- State management (hidden/highlighted) ----


def load_state(username: str) -> dict:
    """Load hidden/highlighted haoke item IDs."""
    return _state_store.load(username)


def save_state(username: str, state: dict):
    """Save haoke state."""
    _state_store.save(username, state)


def delete_expired_hidden(username: str, expired_ids: list) -> dict:
    return _state_store.delete_expired_hidden(username, expired_ids)




def update_state(username: str, action: str, item_id: int) -> dict:
    """Apply a state action: hide, unhide, highlight, unhighlight."""
    return _state_store.update(username, action, item_id)


def update_override(username: str, item_id, patch=None, restore=False) -> dict:
    return _state_store.update_override(username, item_id, patch, restore)
