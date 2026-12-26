"""Haoke Platform (Zhitu AI Haoke) client for Tongji University.

Login flow:
  1. POST /api/auth/getRsaKey  with {"encType":"aes", "requestId"} -> {keyId, key}
  2. AES-256-ECB encrypt password with the server-provided key (Base64 decoded)
  3. POST /api/auth/userNoLogin -> token in response body and haoke-token cookie
  4. Use token as Authorization: Bearer for subsequent API calls
"""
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
from platform_state import PlatformStateStore, filter_retention_candidates, state_to_retention_map
from platforms.base import merge_platform_items_with_retention
from storage import load_or_create_bytes, locked_json_update, read_json_file, write_json_file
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
KEY_FILE = DATA_DIR / ".encryption_key"

# In-memory token cache, keyed by username
_token_cache: dict[str, dict] = {}
HAOKE_CACHE_TTL_SECONDS = 30 * 60
_refresh_lock = threading.Lock()
_AUTH_ERROR_CODES = {401, 403, 10001, 10002, 20001, 20002, 40001, "401", "403", "10001", "10002"}
_AUTH_ERROR_KEYWORDS = ("token", "登录", "过期", "失效", "未授权", "unauthorized", "expired", "认证失败")


class HaokeAuthError(Exception):
    """Raised when Haoke API rejects or expires the bearer token."""


class HaokeApiError(Exception):
    """Raised when Haoke API returns a non-auth error or fails over network."""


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
    # Invalidate token cache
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
    """Login to haoke platform and return token."""
    session = requests.Session()
    session.headers.update({
        "__tenant__": "tongji",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    })

    # Step 1: Get AES key from server
    logger.info("Requesting AES key from haoke...")
    rid = str(uuid.uuid4())
    try:
        r = session.post(
            f"{BASE_URL}/api/auth/getRsaKey",
            json={"encType": "aes", "requestId": rid},
            timeout=15,
        )
        rsa_data = r.json()
        if rsa_data.get("code") != 200:
            logger.error(f"getRsaKey failed: {rsa_data.get('message')}")
            return None
        key_id = rsa_data["data"]["keyId"]
        aes_key_b64 = rsa_data["data"]["key"]
    except Exception as e:
        logger.error(f"getRsaKey error: {e}")
        return None

    # Step 2: Encrypt password with server AES key
    encrypted_pwd = _encrypt_password_aes(password, aes_key_b64)

    # Step 3: Login
    logger.info("Logging in to haoke...")
    rid = str(uuid.uuid4())
    try:
        r = session.post(
            f"{BASE_URL}/api/auth/userNoLogin",
            json={
                "autoLogin": False,
                "tenantId": TENANT_ID,
                "userNo": haoke_username,
                "userPassword": encrypted_pwd,
                "keyId": key_id,
                "deviceType": "pc",
                "encType": "aes",
                "requestId": rid,
            },
            timeout=15,
        )
        login_data = r.json()
        if login_data.get("code") != 200:
            msg = login_data.get("message", "登录失败")
            logger.error(f"Login failed: {msg}")
            return None

        # Extract token from response
        token = login_data.get("data", {}).get("token")
        if not token:
            # Try from cookie
            token = session.cookies.get("haoke-token")

        if token:
            logger.info("Login successful, token obtained")
            return token
        else:
            logger.error("Login succeeded but no token found")
            return None

    except Exception as e:
        logger.error(f"Login error: {e}")
        return None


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
        with auth.account_operation(username):
            if auth.session_identity(username) == identity and _connection_revision(username) == revision:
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
) -> list[dict]:
    """Retain previously cached unfinished items within retention_days via shared helper."""
    original_ids = {}
    for group in (old_items or (), fresh_items or ()):
        for item in group:
            if isinstance(item, dict) and item.get("id") is not None:
                original_ids[str(item["id"])] = item["id"]

    merged = merge_platform_items_with_retention(
        filter_retention_candidates(old_items, fresh_items),
        fresh_items or [],
        local_states,
        now,
        retention_days=retention_days,
    )
    for item in merged:
        raw_id = item.get("id")
        if raw_id in original_ids:
            item["id"] = original_ids[raw_id]

    merged.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))
    return merged


def fetch_haoke_todos(username: str, publish=True) -> dict:
    """Fetch todo items from haoke platform.

    Returns: {ok, data, cached, need_setup, error}
    """
    if not has_credentials(username):
        return {"ok": False, "error": "请先设置好课平台账号密码", "data": [], "need_setup": True}

    token = _get_token(username)
    if not token:
        return {
            "ok": False,
            "error": "好课平台登录失败，请检查账号密码",
            "data": [],
            "code": "needs_reauth",
            "needs_reauth": True,
        }

    cache_file = user_dir(username) / "haoke_cache.json"
    old_items = read_json_file(cache_file, []) if cache_file.exists() else []

    try:
        try:
            items = _fetch_all_todos(token)
        except HaokeAuthError:
            logger.info("Haoke token rejected, retrying once after re-login")
            _token_cache.pop(username, None)
            new_token = _get_token(username)
            if not new_token:
                fallback = _fallback_cache(username)
                fallback.update(
                    code="needs_reauth",
                    needs_reauth=True,
                    error="好课登录态已失效，自动重登失败，请重新配置账号密码",
                )
                return fallback
            items = _fetch_all_todos(new_token)

        local_states = state_to_retention_map(load_state(username))
        merged = _merge_retained_items(items, old_items, local_states=local_states)
        # Cache on success
        if publish:
            write_json_file(cache_file, merged)
        return {"ok": True, "data": merged, "cached": False}
    except HaokeAuthError:
        logger.warning("Haoke auth failed after retry")
        fallback = _fallback_cache(username)
        fallback.update(
            code="needs_reauth",
            needs_reauth=True,
            error="好课登录态已失效，请重新配置账号密码",
        )
        return fallback
    except Exception as e:
        logger.warning("Haoke todo fetch failed (%s)", type(e).__name__)
        return _fallback_cache(username)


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

    try:
        data = r.json()
    except Exception as e:
        raise HaokeApiError(f"listMyClass invalid JSON: {e}") from e

    if not isinstance(data, dict):
        raise HaokeApiError("listMyClass returned non-dict response")

    code = data.get("code")
    msg = data.get("message") or data.get("msg") or ""
    if code == 200:
        payload = data.get("data")
        if not isinstance(payload, dict) or not isinstance(payload.get("teachClassResponseList"), list):
            raise HaokeApiError("listMyClass missing teachClassResponseList")
        courses = payload["teachClassResponseList"]
        logger.info(f"Fetched {len(courses)} courses from haoke")
        return courses

    if _is_auth_error(code=code, message=msg, http_status=http_status):
        raise HaokeAuthError(f"listMyClass auth failed: code={code} message={msg}")

    logger.warning(f"listMyClass failed: code={code}")
    raise HaokeApiError(f"listMyClass failed: code={code} message={msg}")


def _fetch_all_todos(token: str) -> list[dict]:
    """Fetch todos from all relevant haoke API endpoints, scoped to each course."""
    headers = {
        "__tenant__": "tongji",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "Mozilla/5.0",
    }
    session = requests.Session()
    session.headers.update(headers)

    try:
        # First, get the user's courses (reusing the same Session; fail-closed on error)
        courses = _fetch_my_courses(token, session=session)
        if not courses:
            return []

        all_items = []
        seen_task_ids = set()

        for course in courses:
            class_id = course.get("classId")
            instance_id = course.get("instanceId")
            course_name = course.get("instanceName") or course.get("className") or ""

            # 1. listTask with classId (flat task list)
            if class_id:
                try:
                    body = {"page": {"pageNo": 1, "pageSize": 200}, "classId": class_id, "requestId": str(uuid.uuid4())}
                    r = session.post(f"{BASE_URL}/api/learn/task/listTask", json=body, timeout=20)
                    if r.status_code in (401, 403):
                        raise HaokeAuthError(f"listTask HTTP {r.status_code}")
                    if r.status_code == 200:
                        data = r.json()
                        if data.get("code") == 200:
                            row_list = data.get("data", {}).get("rowList", [])
                            for task in row_list:
                                tid = task.get("taskId")
                                if tid and tid not in seen_task_ids:
                                    seen_task_ids.add(tid)
                                    norm = _normalize_task(task, course_name)
                                    if norm:
                                        all_items.append(norm)
                            logger.info(f"Fetched {len(row_list)} tasks via listTask for course {course_name}")
                        elif _is_auth_error(code=data.get("code"), message=data.get("message", "")):
                            raise HaokeAuthError(f"listTask auth error: code={data.get('code')}")
                        else:
                            logger.warning(f"listTask for classId={class_id}: code={data.get('code')}")
                except HaokeAuthError:
                    raise
                except Exception as e:
                    logger.warning(f"listTask failed for classId={class_id}: {e}")

            # 2. listEasyTask with classId
            if class_id:
                try:
                    body = {"page": {"pageNo": 1, "pageSize": 200}, "classId": class_id, "requestId": str(uuid.uuid4())}
                    r = session.post(f"{BASE_URL}/api/learn/task/listEasyTask", json=body, timeout=20)
                    if r.status_code in (401, 403):
                        raise HaokeAuthError(f"listEasyTask HTTP {r.status_code}")
                    if r.status_code == 200:
                        data = r.json()
                        if data.get("code") == 200:
                            row_list = data.get("data", {}).get("rowList", [])
                            for task in row_list:
                                tid = task.get("taskId")
                                if tid and tid not in seen_task_ids:
                                    seen_task_ids.add(tid)
                                    norm = _normalize_task(task, course_name)
                                    if norm:
                                        all_items.append(norm)
                            logger.info(f"Fetched {len(row_list)} tasks via listEasyTask for course {course_name}")
                        elif _is_auth_error(code=data.get("code"), message=data.get("message", "")):
                            raise HaokeAuthError(f"listEasyTask auth error: code={data.get('code')}")
                        else:
                            logger.warning(f"listEasyTask for classId={class_id}: code={data.get('code')}")
                except HaokeAuthError:
                    raise
                except Exception as e:
                    logger.warning(f"listEasyTask failed for classId={class_id}: {e}")

            # 3. listUnitTask with instanceId (chapter-organized tasks)
            if instance_id:
                try:
                    body = {"instanceId": instance_id, "requestId": str(uuid.uuid4())}
                    r = session.post(f"{BASE_URL}/api/learn/task/listUnitTask", json=body, timeout=20)
                    if r.status_code in (401, 403):
                        raise HaokeAuthError(f"listUnitTask HTTP {r.status_code}")
                    if r.status_code == 200:
                        data = r.json()
                        if data.get("code") == 200:
                            chapter_list = data.get("data", {}).get("chapterList", [])
                            for chapter in chapter_list:
                                for lecture in chapter.get("lectureList", []):
                                    for task in lecture.get("taskList", []):
                                        tid = task.get("taskId")
                                        if tid and tid not in seen_task_ids:
                                            seen_task_ids.add(tid)
                                            norm = _normalize_task(task, course_name)
                                            if norm:
                                                all_items.append(norm)
                            logger.info(f"Fetched unit tasks for course {course_name} across {len(chapter_list)} chapters")
                        elif _is_auth_error(code=data.get("code"), message=data.get("message", "")):
                            raise HaokeAuthError(f"listUnitTask auth error: code={data.get('code')}")
                except HaokeAuthError:
                    raise
                except Exception as e:
                    logger.warning(f"listUnitTask failed for instanceId={instance_id}: {e}")

        # Deduplicate and sort
        all_items.sort(key=lambda x: (0 if x["due_ts"] else 1, x["due_ts"] or ""))
        return all_items
    finally:
        session.close()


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


def get_cached_todos(username: str, now: float | None = None) -> dict | None:
    """Load cached haoke todos with freshness metadata, if cache exists."""
    with _refresh_lock:
        result = _get_cached_todos(username, now)
        if result is not None:
            result["refreshing"] = is_refreshing(username)
        return result


def _get_cached_todos(username: str, now: float | None = None) -> dict | None:
    cache_file = _cache_file(username)
    if not cache_file.exists():
        return None
    items = read_json_file(cache_file, [])
    fetched_at = cache_file.stat().st_mtime
    if now is None:
        now = time.time()
    return {
        "ok": True,
        "data": items,
        "cached": True,
        "fetched_at": fetched_at,
        "stale": now - fetched_at > HAOKE_CACHE_TTL_SECONDS,
    }


def _run_background_refresh(username: str, initial_identity=None, revision=None):
    import http_sync
    initial_identity = initial_identity or http_sync.get_account_identity(username)
    revision = _connection_revision(username) if revision is None else revision
    if initial_identity is None or not has_credentials(username):
        return
    result = fetch_haoke_todos(username, publish=False)
    with auth.account_operation(username):
        if http_sync.get_account_identity(username) != initial_identity or not has_credentials(username) or _connection_revision(username) != revision:
            return
        needs_reauth = bool(result.get("needs_reauth") or result.get("code") == "needs_reauth")
        if result.get("ok") and not result.get("cached") and not needs_reauth:
            write_json_file(_cache_file(username), result["data"])
        platform_sync.record_result(
            username, "haoke",
            ok=bool(result.get("ok")) and not bool(result.get("cached")) and not needs_reauth,
            has_cache=_cache_file(username).exists(),
            cached=bool(result.get("cached")),
            error_code="needs_reauth" if needs_reauth else result.get("code"),
            error_message=result.get("error") or ("好课刷新失败，已保留上次数据" if not result.get("ok") or result.get("cached") else None),
            needs_reauth=needs_reauth,
        )
    return result


def start_background_refresh(username: str) -> bool:
    import http_sync
    identity = http_sync.get_account_identity(username)
    revision = _connection_revision(username)
    return http_sync.submit_http_sync(username, "haoke",
        lambda: _run_background_refresh(username, identity, revision), is_connected_fn=has_credentials)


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
