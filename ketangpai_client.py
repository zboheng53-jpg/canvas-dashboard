"""Ketangpai (课堂派) client for canvas-dashboard.

Login flows:
  1. Phone + SMS:
     - POST /UserApi/sendCode (optionally with captcha from /UserApi/getFigureCode)
     - POST /UserApi/loginByMobile with {mobile, code} to get token
  2. Account + Password:
     - POST /UserApi/login with {email, password} to get token
  3. Token usage:
     - Subsequent requests send HTTP Header "token: <token>"
"""
from __future__ import annotations

import base64
import json
import logging
import time as time_module
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import auth
import http_sync
import platform_sync
import settings
import sync_credibility
from credential_vault import SchemaAnomalyError
from platform_state import PlatformStateStore, state_to_retention_map
from platforms.base import merge_platform_items_with_retention
from storage import load_or_create_bytes, locked_json_update, read_json_file, write_json_file
from time_semantics import now_shanghai
from user_paths import DATA_DIR, user_dir

logger = logging.getLogger(__name__)

BASE_URL = settings.KETANGPAI_BASE_URL
WEB_URL = settings.KETANGPAI_WEB_URL
CST = timezone(timedelta(hours=8))
MAX_COURSE_CONTENT_PAGES = 10
PAGE_LIMIT = 50
_state_store = PlatformStateStore(
    lambda username: user_dir(username) / "ketangpai_state.json",
    str,
    cache_filename="ketangpai_cache.json",
)

KEY_FILE = DATA_DIR / ".encryption_key"
_REAL_REQUESTS_POST = requests.post
_REAL_REQUESTS_GET = requests.get
_AUTH_EXPIRED_CODES = {401, 403, 10001, 10002, 20001, 20002, 30001, 30002, 40001, "401", "403", "10001", "10002"}
_AUTH_EXPIRED_KEYWORDS = ("token", "登录", "过期", "失效", "未授权", "重新登录", "unauthorized", "expired")


def _http_post(session: requests.Session | None, url: str, **kwargs):
    if session is not None and requests.post is _REAL_REQUESTS_POST:
        return session.post(url, **kwargs)
    return requests.post(url, **kwargs)


def _http_get(session: requests.Session | None, url: str, **kwargs):
    if session is not None and requests.get is _REAL_REQUESTS_GET:
        return session.get(url, **kwargs)
    return requests.get(url, **kwargs)


def _response_content_type(resp) -> str | None:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    try:
        ct = headers.get("Content-Type") or headers.get("content-type")
        return ct if isinstance(ct, str) else None
    except Exception:
        return None


def _parse_json_response(resp) -> dict:
    """Validate HTTP 2xx body against HTML/non-JSON anomalies and return a JSON dict."""
    raw_text = getattr(resp, "text", None)
    content_type = _response_content_type(resp)
    if isinstance(raw_text, (str, bytes)):
        anomaly = sync_credibility.classify_http_200_anomaly(
            raw_text,
            expected_kind="json",
            content_type=content_type,
        )
        if anomaly is not None:
            raise SchemaAnomalyError(
                anomaly.message,
                code=anomaly.anomaly_code,
                detail=anomaly.detail,
            )
    try:
        data = resp.json()
    except Exception as exc:
        if isinstance(raw_text, (str, bytes)):
            anomaly = sync_credibility.classify_http_200_anomaly(
                raw_text,
                expected_kind="json",
                content_type=content_type,
            )
            if anomaly is not None:
                raise SchemaAnomalyError(
                    anomaly.message,
                    code=anomaly.anomaly_code,
                    detail=anomaly.detail,
                ) from exc
        raise SchemaAnomalyError(
            "课堂派返回非 JSON 数据，已保留上次数据",
            code="invalid_json_payload",
            detail=str(exc),
        ) from exc
    if not isinstance(data, dict):
        raise SchemaAnomalyError(
            "课堂派数据结构异常，已保留上次数据",
            code="unexpected_json_root",
        )
    return data


def _is_auth_expired_response(data: dict | None, http_status: int | None = None) -> bool:
    if http_status in (401, 403):
        return True
    if not isinstance(data, dict):
        return False
    if data.get("status") == 1:
        return False
    if data.get("code") in _AUTH_EXPIRED_CODES:
        return True
    msg = str(data.get("message") or data.get("msg") or "").lower()
    return any(kw in msg for kw in _AUTH_EXPIRED_KEYWORDS)


def _get_or_create_key() -> bytes:
    return load_or_create_bytes(KEY_FILE, Fernet.generate_key)


def _encrypt_token(plain: str) -> str:
    f = Fernet(_get_or_create_key())
    return f.encrypt(plain.encode()).decode()


def _decrypt_token(cipher: str) -> str:
    f = Fernet(_get_or_create_key())
    return f.decrypt(cipher.encode()).decode()


def _encrypt_password(password: str) -> str:
    """Encrypt password for Ketangpai using AES-128-CBC PKCS7 padding."""
    key = b"ktp4567890123456"
    iv = b"ktp4567890123456"
    padder = padding.PKCS7(128).padder()
    padded = padder.update(password.encode("utf-8")) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(encrypted).decode("utf-8")


def _connection_revision(username: str) -> int:
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return 0
    try:
        return int(read_json_file(config_file, {}).get("ketangpai_connection_revision", 0) or 0)
    except Exception:
        return 0


def _resolve_expected_identity(username: str, expected_identity=None):
    if expected_identity is not None:
        return expected_identity
    try:
        resolved_root = user_dir(username).parent.parent.resolve()
        if auth.DATA_DIR.resolve() == resolved_root:
            return auth.session_identity(username)
    except Exception:
        pass
    return None


# ---- SMS & Captcha ----

def get_figure_code() -> dict:
    """Fetch graphical captcha if required for SMS verification."""
    try:
        r = requests.post(
            f"{BASE_URL}/UserApi/getFigureCode",
            json={"reqtimestamp": int(time_module.time() * 1000)},
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        data = r.json()
        if data.get("status") == 1:
            res = data.get("data", {})
            img_url = res.get("url")
            sessionid = res.get("sessionid")
            image_data = None
            if img_url:
                try:
                    img_resp = requests.get(
                        img_url,
                        headers={"Referer": f"{WEB_URL}/"},
                        timeout=5,
                    )
                    if img_resp.status_code == 200:
                        content_type = img_resp.headers.get("Content-Type", "image/png")
                        b64 = base64.b64encode(img_resp.content).decode("ascii")
                        image_data = f"data:{content_type};base64,{b64}"
                except Exception as img_err:
                    logger.warning(f"Ketangpai fetch figure image failed: {img_err}")
            return {
                "ok": True,
                "url": img_url,
                "sessionid": sessionid,
                "image_data": image_data,
            }
        return {"ok": False, "error": data.get("message", "获取图形验证码失败")}
    except Exception as e:
        logger.error(f"Ketangpai get figure code failed: {e}")
        return {"ok": False, "error": f"获取图形验证码失败: {e}"}


def send_sms(phone: str, verify: str = "", sessionid: str = "") -> dict:
    """Send SMS verification code to phone."""
    try:
        payload = {
            "verify": verify,
            "mobile": phone,
            "sessionid": sessionid,
            "secondDomain": "",
            "type": "login",
            "reqtimestamp": int(time_module.time() * 1000),
        }
        r = requests.post(
            f"{BASE_URL}/UserApi/sendCode",
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        data = r.json()
        if data.get("status") == 1:
            return {"ok": True, "message": "验证码已发送"}
        err_msg = data.get("message", "发送失败")
        code = data.get("code")
        if code == 30106 or err_msg == "验证码输入错误":
            err_msg = "图形验证码计算错误，请重新输入"
        elif code in (30117, "30117"):
            err_msg = "该手机号未在课堂派注册"
        return {"ok": False, "error": err_msg, "code": code}
    except Exception as e:
        logger.error(f"Ketangpai SMS send failed: {e}")
        return {"ok": False, "error": f"发送失败: {e}"}


# ---- Login ----

def phone_login(username: str, phone: str, code: str) -> dict:
    """Login with mobile phone + SMS code."""
    try:
        payload = {
            "mobile": phone,
            "code": code,
            "remember": "1",
            "source_type": 1,
            "reqtimestamp": int(time_module.time() * 1000),
        }
        r = requests.post(
            f"{BASE_URL}/UserApi/loginByMobile",
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        data = r.json()
        if data.get("status") == 1:
            token = data["data"]["token"]
            _save_token(username, token)
            return {"ok": True}
        return {"ok": False, "error": data.get("message", "登录失败")}
    except Exception as e:
        logger.error(f"Ketangpai phone login failed: {e}")
        return {"ok": False, "error": f"登录失败: {e}"}


def password_login(
    username: str,
    account: str,
    password: str,
    remember_password: bool = False,
    bump_revision: bool = True,
) -> dict:
    """Login with account (email/phone) + password.

    When remember_password=True, encrypts and stores credentials for silent token renewal.
    """
    try:
        payload = {
            "email": account,
            "password": _encrypt_password(password),
            "encryption": 1,
            "remember": "1",
            "source_type": 1,
            "reqtimestamp": int(time_module.time() * 1000),
        }
        r = requests.post(
            f"{BASE_URL}/UserApi/login",
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        status = getattr(r, "status_code", 200)
        if isinstance(status, int):
            if status in (401, 403):
                return {"ok": False, "code": "needs_reauth", "needs_reauth": True, "error": "课堂派账号或密码错误"}
            if status == 429 or status >= 500:
                if not bump_revision:
                    return {"ok": False, "code": "upstream_unavailable"}
                return {"ok": False, "code": "upstream_unavailable", "error": f"课堂派服务暂时不可用 (HTTP {status})"}
            if status >= 400:
                if not bump_revision:
                    return {"ok": False, "code": "upstream_unavailable"}
                return {"ok": False, "error": f"登录失败 (HTTP {status})"}
        data = _parse_json_response(r)
        if data.get("status") == 1:
            data_obj = data.get("data")
            token = data_obj.get("token") if isinstance(data_obj, dict) else None
            if not token:
                raise SchemaAnomalyError("课堂派登录响应缺少 token，已保留上次数据", code="schema_missing_token")
            _save_token(username, token, bump_revision=bump_revision)
            if remember_password:
                _save_credentials(username, account, password)
            else:
                _clear_saved_credentials(username)
            return {"ok": True}
        return {"ok": False, "code": "invalid_credentials", "error": data.get("message", "登录失败")}
    except auth.AccountIdentityChanged:
        raise
    except SchemaAnomalyError as exc:
        logger.warning("Ketangpai password login schema anomaly: %s", exc.anomaly_code)
        return {
            "ok": False,
            "code": exc.anomaly_code,
            "schema_anomaly": True,
            "error": str(exc),
        }
    except Exception as e:
        logger.error(f"Ketangpai password login failed: {e}")
        if not bump_revision:
            return {"ok": False, "code": "upstream_unavailable"}
        return {"ok": False, "error": f"登录失败: {e}"}


def _save_credentials(username: str, account: str, password: str):
    config_file = user_dir(username) / "config.json"
    enc = _encrypt_token(json.dumps({"account": account, "password": password}, ensure_ascii=False))

    def update(config):
        config["ketangpai_credentials_encrypted"] = enc
        return config

    locked_json_update(config_file, {}, update)


def _clear_saved_credentials(username: str):
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return

    def update(config):
        config.pop("ketangpai_credentials_encrypted", None)
        return config

    try:
        locked_json_update(config_file, {}, update)
    except Exception:
        pass


def _load_saved_credentials(username: str) -> tuple[str | None, str | None]:
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return None, None
    try:
        config = read_json_file(config_file, {})
        enc = config.get("ketangpai_credentials_encrypted")
        if enc:
            payload = json.loads(_decrypt_token(enc))
            acc = payload.get("account")
            pwd = payload.get("password")
            if acc and pwd:
                return str(acc), str(pwd)
    except Exception:
        pass
    return None, None


def _try_auto_reauth(username: str) -> str | None:
    """Attempt silent token renewal using encrypted saved password (if opted in)."""
    account, password = _load_saved_credentials(username)
    if not account or not password:
        return None
    res = password_login(username, account, password, remember_password=True, bump_revision=False)
    if res.get("ok"):
        return _load_token(username)
    if res.get("schema_anomaly"):
        raise SchemaAnomalyError(
            res.get("error") or "课堂派登录接口返回异常结构，已保留上次数据",
            code=res.get("code") or "schema_anomaly",
        )
    if res.get("code") == "upstream_unavailable":
        raise requests.RequestException("课堂派暂时无法刷新会话")
    return None


def _save_token(username: str, token: str, bump_revision: bool = True):
    config_file = user_dir(username) / "config.json"
    enc = _encrypt_token(token)

    def update(config):
        config["ketangpai_token_encrypted"] = enc
        if bump_revision:
            config["ketangpai_connection_revision"] = int(config.get("ketangpai_connection_revision", 0)) + 1
        return config

    locked_json_update(config_file, {}, update)


def _load_token(username: str) -> str | None:
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return None
    try:
        config = read_json_file(config_file, {})
        enc = config.get("ketangpai_token_encrypted")
        if enc:
            return _decrypt_token(enc)
    except Exception:
        pass
    return None


def has_token(username: str) -> bool:
    return _load_token(username) is not None


def logout(username: str):
    config_file = user_dir(username) / "config.json"
    if config_file.exists():
        def update(config):
            config.pop("ketangpai_token_encrypted", None)
            config.pop("ketangpai_credentials_encrypted", None)
            config["ketangpai_connection_revision"] = int(config.get("ketangpai_connection_revision", 0)) + 1
            return config
        locked_json_update(config_file, {}, update)


def _get_token(username: str) -> str | None:
    return _load_token(username)


def fetch_courses(username: str, session: requests.Session | None = None, token: str | None = None) -> dict:
    """Fetch courses list for the current user."""
    token = token or _get_token(username)
    if not token:
        return {"ok": False, "error": "未登录课堂派"}
    try:
        r = _http_post(
            session,
            f"{BASE_URL}/courseApi/simpleLists",
            json={"reqtimestamp": int(time_module.time() * 1000)},
            headers={"token": token, "Content-Type": "application/json"},
            timeout=15,
        )
        http_status = getattr(r, "status_code", 200)
        if http_status in (401, 403):
            return {"ok": False, "error": "课堂派登录态已失效，请重新登录", "code": "needs_reauth", "needs_reauth": True}
        if isinstance(http_status, int) and http_status >= 400:
            return {"ok": False, "error": f"获取课程失败 (HTTP {http_status})", "code": f"http_{http_status}"}
        data = _parse_json_response(r)
        if data.get("status") == 1:
            payload = data.get("data")
            if not isinstance(payload, dict) or not {"lists", "toplists"}.intersection(payload):
                return {
                    "ok": False,
                    "error": "课堂派课程列表结构异常，已保留上次数据",
                    "code": "schema_invalid_course_list",
                    "schema_anomaly": True,
                }
            raw_lists = payload.get("lists", [])
            raw_top = payload.get("toplists", [])
            if not isinstance(raw_lists, list) or not isinstance(raw_top, list):
                return {
                    "ok": False,
                    "error": "课堂派课程列表结构异常，已保留上次数据",
                    "code": "schema_invalid_course_list",
                    "schema_anomaly": True,
                }
            combined = raw_top + raw_lists
            if combined:
                anomaly = sync_credibility.validate_non_empty_records_schema(
                    combined,
                    [("id",)],
                    entity_name="ketangpai_courses",
                )
                if anomaly is not None:
                    return {
                        "ok": False,
                        "error": anomaly.message,
                        "code": anomaly.anomaly_code,
                        "schema_anomaly": True,
                    }
            seen = set()
            courses = []
            for item in combined:
                cid = item.get("id")
                if cid and cid not in seen:
                    seen.add(cid)
                    courses.append({
                        "id": cid,
                        "coursename": item.get("coursename", ""),
                        "classname": item.get("classname", ""),
                        "semester": item.get("semester", ""),
                        "term": item.get("term", ""),
                        "fixTerm": str(item.get("fixTerm", "")),
                        "role": item.get("role", 0),
                        "classending": str(item.get("classending", "0")),
                    })
            return {"ok": True, "courses": courses}
        if _is_auth_expired_response(data, http_status=http_status):
            return {
                "ok": False,
                "error": data.get("message", "课堂派登录态已失效，请重新登录"),
                "code": "needs_reauth",
                "needs_reauth": True,
            }
        return {"ok": False, "error": data.get("message", "获取课程失败"), "code": "directory_api_error"}
    except SchemaAnomalyError as exc:
        logger.warning("Ketangpai fetch_courses schema anomaly: %s", exc.anomaly_code)
        return {
            "ok": False,
            "error": str(exc),
            "code": exc.anomaly_code,
            "schema_anomaly": True,
        }
    except Exception as e:
        logger.error(f"Fetch ketangpai courses failed: {e}")
        return {"ok": False, "error": f"获取课程失败: {e}", "code": "directory_network_error"}


def _parse_ketangpai_time(val) -> tuple[str, str, str | None]:
    """Parse timestamp int/str or datetime string to (due_str, due_date, due_ts)."""
    if not val:
        return "", "", None
    dt = None
    if isinstance(val, (int, float)):
        ts = val / 1000 if val > 1e11 else val
        try:
            dt = datetime.fromtimestamp(ts, tz=CST)
        except (ValueError, OSError):
            pass
    elif isinstance(val, str):
        val = val.strip()
        if val.isdigit():
            n = int(val)
            ts = n / 1000 if n > 1e11 else n
            try:
                dt = datetime.fromtimestamp(ts, tz=CST)
            except (ValueError, OSError):
                pass
        else:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(val, fmt).replace(tzinfo=CST)
                    break
                except ValueError:
                    continue
            if dt is None:
                try:
                    dt = datetime.fromisoformat(val)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=CST)
                except ValueError:
                    pass

    if dt:
        return dt.strftime("%m-%d %H:%M"), dt.strftime("%Y-%m-%d %H:%M:%S"), dt.isoformat()
    return "", "", None


def _is_homework_completed(rec: dict) -> bool:
    """Return True if a Ketangpai homework record is submitted or graded."""
    mstatus_raw = rec.get("mstatus", 0)
    mstatus_str = str(mstatus_raw if mstatus_raw is not None else 0).strip()
    if mstatus_str == "3":
        return False
    if mstatus_str in ("1", "2", "4"):
        return True
    submit_state = str(rec.get("submit_state", "") or "").strip()
    if submit_state in ("4", "5", "6", "7", "8", "9", "10", "11"):
        return True
    if rec.get("submitted") is True:
        return True
    return False


def _parse_assignment(rec: dict, course_id: str, course_name: str) -> dict:
    """Parse homework record (contenttype=4) without discarding completed items."""
    raw_id = rec.get("id")
    if raw_id is None or str(raw_id).strip() == "":
        raise SchemaAnomalyError("课堂派作业缺少 id 字段，已保留上次数据", code="schema_missing_id")

    title = rec.get("title") or "未命名作业"
    endtime = rec.get("endtime")
    mstatus = rec.get("mstatus", 0)

    is_submitted = _is_homework_completed(rec)
    remote_status = "submitted" if is_submitted else "pending"

    due_str, due_date, due_ts = _parse_ketangpai_time(endtime)

    return {
        "id": f"ktp_hw_{raw_id}",
        "title": title,
        "course": course_name,
        "course_id": str(course_id),
        "due_str": due_str,
        "due_date": due_date,
        "due_ts": due_ts,
        "type": "作业",
        "type_raw": "assignment",
        "item_type": "assignment",
        "remote_status": remote_status,
        "url": f"{WEB_URL}/courseHome?courseId={course_id}&tabActive=4",
        "submitted": is_submitted,
        "mstatus": mstatus,
    }


def _parse_test(rec: dict, course_id: str, course_name: str) -> dict:
    """Parse test/exam record (contenttype=6) without discarding completed items."""
    raw_id = rec.get("id")
    if raw_id is None or str(raw_id).strip() == "":
        raise SchemaAnomalyError("课堂派测验缺少 id 字段，已保留上次数据", code="schema_missing_id")

    title = rec.get("title") or "随堂测试"
    endtime = rec.get("endtime")
    submit_state = rec.get("submit_state")
    over = rec.get("over", 0)

    is_submitted = (
        (submit_state not in (0, "0", None, ""))
        or (over in (1, "1", True))
        or (rec.get("submitted") is True)
    )
    remote_status = "submitted" if is_submitted else "pending"

    due_str, due_date, due_ts = _parse_ketangpai_time(endtime)

    return {
        "id": f"ktp_test_{raw_id}",
        "title": title,
        "course": course_name,
        "course_id": str(course_id),
        "due_str": due_str,
        "due_date": due_date,
        "due_ts": due_ts,
        "type": "测验",
        "type_raw": "exam",
        "item_type": "quiz",
        "remote_status": remote_status,
        "url": f"{WEB_URL}/courseHome?courseId={course_id}&tabActive=6",
        "submitted": is_submitted,
    }


class _KetangpaiAuthError(Exception):
    """Internal signal that Ketangpai rejected the current token."""


class _KetangpaiCourseError(Exception):
    """Internal signal that a course content scan failed transiently or mid-pagination."""

    def __init__(self, reason: str, *, error_code: str = "course_fetch_failed"):
        super().__init__(reason)
        self.reason = reason
        self.error_code = error_code


class _IncompleteCoursePages(Exception):
    def __init__(self, items, *, reason: str = "课程分页超出上限，数据未完整加载", error_code: str = "pagination_overflow"):
        super().__init__(reason)
        self.items = items
        self.reason = reason
        self.error_code = error_code


def _scan_course_content(
    token: str,
    course_id: str,
    course_name: str,
    content_type: int,
    session: requests.Session | None = None,
    *,
    raise_on_error: bool = False,
) -> list[dict] | None:
    """Fetch homework or tests for one course across bounded pages.

    Raises _KetangpaiAuthError on token expiry and _IncompleteCoursePages on pagination cap overflow.
    When ``raise_on_error=True``, propagates SchemaAnomalyError and _KetangpaiCourseError.
    """
    items: list[dict] = []
    page = 1
    max_pages = MAX_COURSE_CONTENT_PAGES

    try:
        while page <= max_pages:
            payload = {
                "courseid": course_id,
                "courserole": 0,
                "contenttype": content_type,
                "dirid": "0",
                "lessonlink": [],
                "desc": "3",
                "page": page,
                "limit": PAGE_LIMIT,
                "sort": [],
                "reqtimestamp": int(time_module.time() * 1000),
            }
            r = _http_post(
                session,
                f"{BASE_URL}/FutureV2/CourseMeans/getCourseContent",
                json=payload,
                headers={"token": token, "Content-Type": "application/json"},
                timeout=15,
            )
            http_status = getattr(r, "status_code", 200)
            if http_status in (401, 403):
                raise _KetangpaiAuthError(f"HTTP {http_status}")
            if isinstance(http_status, int) and http_status >= 400:
                raise _KetangpaiCourseError(
                    f"第 {page} 页返回 HTTP {http_status}" if page > 1 else f"HTTP {http_status}",
                    error_code="pagination_failed" if page > 1 else f"http_{http_status}",
                )
            data = _parse_json_response(r)
            if data.get("status") != 1:
                if _is_auth_expired_response(data, http_status=http_status):
                    raise _KetangpaiAuthError(data.get("message", "token expired"))
                raise _KetangpaiCourseError(
                    str(data.get("message") or (f"第 {page} 页获取失败" if page > 1 else "课程任务请求失败")),
                    error_code="pagination_failed" if page > 1 else "course_api_error",
                )
            content = data.get("data")
            if not isinstance(content, dict):
                raise SchemaAnomalyError("课堂派课程任务结构异常，已保留上次数据", code="schema_invalid_content")

            # Explicit key membership check so legitimate empty lists [] never fall through.
            if "lists" in content:
                records = content["lists"]
            elif "list" in content:
                records = content["list"]
            else:
                raise SchemaAnomalyError("课堂派课程任务缺少 list/lists 字段，已保留上次数据", code="schema_missing_list_key")

            if not isinstance(records, list):
                raise SchemaAnomalyError("课堂派课程任务列表类型异常，已保留上次数据", code="schema_invalid_list")

            if records:
                anomaly = sync_credibility.validate_non_empty_records_schema(
                    records,
                    [("id",), ("title",)],
                    entity_name="ketangpai_items",
                )
                if anomaly is not None:
                    raise SchemaAnomalyError(anomaly.message, code=anomaly.anomaly_code)

            for rec in records:
                parsed = (
                    _parse_assignment(rec, course_id, course_name)
                    if content_type == 4
                    else _parse_test(rec, course_id, course_name)
                )
                if parsed is not None:
                    items.append(parsed)

            raw_page_total = content.get("pageTotal")
            if raw_page_total is None:
                if len(records) >= PAGE_LIMIT:
                    raise _KetangpaiCourseError(
                        "分页缺少 pageTotal 字段，数据未完整加载",
                        error_code="pagination_incomplete",
                    )
                return items

            try:
                page_total = int(raw_page_total)
            except (TypeError, ValueError) as exc:
                raise _KetangpaiCourseError(
                    "分页 pageTotal 字段非法，数据未完整加载",
                    error_code="pagination_invalid",
                ) from exc

            if page >= page_total:
                return items
            if page >= max_pages:
                raise _IncompleteCoursePages(
                    items,
                    reason=f"课程分页超过上限({max_pages}页)，数据未完整加载",
                    error_code="pagination_overflow",
                )
            page += 1

        raise _IncompleteCoursePages(items)
    except (_KetangpaiAuthError, _IncompleteCoursePages):
        raise
    except (SchemaAnomalyError, _KetangpaiCourseError):
        if raise_on_error:
            raise
        return None
    except Exception as e:
        logger.warning(f"Failed to scan course {course_id} content {content_type}: {e}")
        if raise_on_error:
            raise _KetangpaiCourseError(
                f"第 {page} 页请求异常: {e}" if page > 1 else f"请求异常: {e}",
                error_code="pagination_failed" if page > 1 else "course_network_error",
            ) from e
        return None


CACHE_TTL = 30 * 60  # 30 minutes


def _item_course_id(item):
    cid = item.get("course_id")
    if cid is not None and str(cid).strip():
        return str(cid).strip()
    return parse_qs((item.get("url") or "").partition("?")[2]).get("courseId", [None])[0]


def _matches_course(item: dict, course_id: str) -> bool:
    cid_str = str(course_id)
    if str(item.get("course_id") or "") == cid_str:
        return True
    return f"courseId={cid_str}" in (item.get("url") or "")


def _needs_reauth_response(cache_file, course_id, error: str = "课堂派登录态已失效，请重新登录") -> dict:
    fallback = _fallback_assignments_cache(cache_file, course_id)
    if fallback is not None:
        fallback.update(code="needs_reauth", needs_reauth=True, sync_state="auth_expired", error=error)
        return fallback
    return {
        "ok": False,
        "error": error,
        "items": [],
        "code": "needs_reauth",
        "needs_reauth": True,
        "sync_state": "auth_expired",
    }


def _fetch_assignments_live(username: str, token: str, cache_file, course_id: str | None) -> tuple[dict | None, bool]:
    """Perform one live fetch pass with a shared Session.

    Returns (result_dict, auth_expired).
    """
    session = requests.Session()
    try:
        has_existing_cache = cache_file.exists()
        courses_res = fetch_courses(username, session=session, token=token)
        if not courses_res.get("ok"):
            if courses_res.get("needs_reauth") or courses_res.get("code") == "needs_reauth":
                return None, True
            err_msg = courses_res.get("error", "获取课程列表失败")
            err_code = courses_res.get("code") or "directory_fetch_failed"
            is_schema = bool(courses_res.get("schema_anomaly"))
            sync_state = "schema_anomaly" if is_schema else "transient_failure"
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state=sync_state,
                has_cache=has_existing_cache,
                directory_confirmed=False,
                expected_scope_count=None,
                anomaly_code=err_code if is_schema else None,
                anomaly_message=err_msg if is_schema else None,
                error_code=err_code,
                error_message=err_msg,
            )
            fallback = _fallback_assignments_cache(cache_file, course_id)
            res = fallback or {"ok": False, "error": err_msg, "items": []}
            res.update(
                sync_state=sync_state,
                code=err_code,
                schema_anomaly=is_schema,
                directory_confirmed=False,
                expected_scope_count=None,
                error=err_msg,
                _outcome=outcome,
                _write_cache_fn=None,
            )
            if is_schema:
                res["anomaly_code"] = err_code
                res["anomaly_message"] = err_msg
            return res, False

        courses = courses_res.get("courses", [])
        old_cache = read_json_file(cache_file, {})
        old_items = old_cache.get("items", [])
        if not isinstance(old_items, list):
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state="schema_anomaly",
                has_cache=has_existing_cache,
                anomaly_code="corrupt_local_cache",
                anomaly_message="课堂派缓存结构异常",
                error_code="corrupt_local_cache",
                error_message="课堂派缓存结构异常",
            )
            return {
                "ok": False,
                "error": "课堂派缓存结构异常",
                "items": [],
                "sync_state": "schema_anomaly",
                "_outcome": outcome,
                "_write_cache_fn": None,
            }, False

        if not courses:
            local_states = state_to_retention_map(load_state(username))
            retained, merge_report = merge_platform_items_with_retention(
                old_items,
                [],
                local_states,
                now_shanghai(),
                return_report=True,
            )
            retained.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))
            sync_state = "complete_empty" if len(retained) == 0 else "complete_success"
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state=sync_state,
                has_cache=True,
                directory_confirmed=True,
                expected_scope_count=0,
                confirmed_scopes=[],
                unconfirmed_scopes=[],
                item_counts=merge_report.to_dict(),
            )
            cache_data = {"_ts": time_module.time(), "items": retained, "courses": [], "sync_complete": True}
            filtered = [i for i in retained if _matches_course(i, course_id)] if course_id else retained
            return {
                "ok": True,
                "items": filtered,
                "cached": False,
                "sync_complete": True,
                "sync_state": sync_state,
                "directory_confirmed": True,
                "expected_scope_count": 0,
                "confirmed_scopes": [],
                "unconfirmed_scopes": [],
                "item_counts": outcome.item_counts,
                "_outcome": outcome,
                "_write_cache_fn": lambda: write_json_file(cache_file, cache_data),
            }, False

        # Filter active courses:
        # Highest fixTerm semester courses PLUS any courses with classending == "0"
        fix_terms = [c["fixTerm"] for c in courses if c.get("fixTerm")]
        latest_term = max(fix_terms) if fix_terms else ""

        active_courses = [
            c for c in courses
            if (latest_term and c.get("fixTerm") == latest_term) or c.get("classending") == "0"
        ]
        if not active_courses:
            active_courses = courses

        logger.info(f"Scanning {len(active_courses)} active Ketangpai courses...")

        live_items: list[dict] = []
        succeeded_course_ids: set[str] = set()
        failed_course_ids: set[str] = set()
        confirmed_scopes: list[dict] = []
        unconfirmed_scopes: list[dict] = []
        schema_errors: list[SchemaAnomalyError] = []

        for c in active_courses:
            cid = str(c["id"])
            cname = str(c.get("coursename") or cid)
            course_ok = True
            course_items: list[dict] = []
            course_reason: str | None = None
            course_err_code: str | None = None
            course_schema_exc: SchemaAnomalyError | None = None

            for ctype in (4, 6):
                try:
                    try:
                        scanned = _scan_course_content(token, cid, cname, ctype, session=session, raise_on_error=True)
                    except TypeError:
                        scanned = _scan_course_content(token, cid, cname, ctype, session=session)
                except _KetangpaiAuthError:
                    return None, True
                except _IncompleteCoursePages as exc:
                    course_ok = False
                    course_reason = course_reason or exc.reason
                    course_err_code = course_err_code or exc.error_code
                    course_items.extend(exc.items)
                    continue
                except SchemaAnomalyError as exc:
                    course_ok = False
                    course_schema_exc = course_schema_exc or exc
                    course_reason = course_reason or str(exc)
                    course_err_code = course_err_code or exc.anomaly_code
                    continue
                except _KetangpaiCourseError as exc:
                    course_ok = False
                    course_reason = course_reason or exc.reason
                    course_err_code = course_err_code or exc.error_code
                    continue

                if scanned is None:
                    course_ok = False
                    course_reason = course_reason or "课程任务获取失败"
                    course_err_code = course_err_code or "course_fetch_failed"
                else:
                    course_items.extend(scanned)

            if course_ok:
                succeeded_course_ids.add(cid)
                confirmed_scopes.append(
                    sync_credibility.SyncScope(id=cid, name=cname, status="confirmed").to_dict()
                )
                live_items.extend(course_items)
            else:
                failed_course_ids.add(cid)
                if course_schema_exc is not None:
                    schema_errors.append(course_schema_exc)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=cid,
                        name=cname,
                        status="unconfirmed",
                        reason=course_reason or "课程任务获取失败",
                        error_code=course_err_code or "course_fetch_failed",
                    ).to_dict()
                )
                if course_schema_exc is None:
                    live_items.extend(course_items)

        # If ZERO courses succeeded, protect existing cache untouched.
        if not succeeded_course_ids and failed_course_ids:
            all_schema = len(schema_errors) == len(failed_course_ids) and len(schema_errors) > 0
            if all_schema:
                first_exc = schema_errors[0]
                outcome = sync_credibility.SyncOutcome(
                    platform="ketangpai",
                    sync_state="schema_anomaly",
                    has_cache=has_existing_cache,
                    directory_confirmed=True,
                    expected_scope_count=len(active_courses),
                    confirmed_scopes=[],
                    unconfirmed_scopes=unconfirmed_scopes,
                    anomaly_code=first_exc.anomaly_code,
                    anomaly_message=str(first_exc),
                    error_code=first_exc.anomaly_code,
                    error_message=str(first_exc),
                )
                fallback = _fallback_assignments_cache(cache_file, course_id)
                res = fallback or {"ok": False, "error": str(first_exc), "items": [], "sync_complete": False}
                res.update(
                    sync_state="schema_anomaly",
                    schema_anomaly=True,
                    code=first_exc.anomaly_code,
                    anomaly_code=first_exc.anomaly_code,
                    anomaly_message=str(first_exc),
                    directory_confirmed=True,
                    expected_scope_count=len(active_courses),
                    confirmed_scopes=[],
                    unconfirmed_scopes=unconfirmed_scopes,
                    failed_courses=[s["name"] for s in unconfirmed_scopes],
                    error=str(first_exc),
                    _outcome=outcome,
                    _write_cache_fn=None,
                )
                return res, False

            err_msg = "课程任务同步不完整，已保留上次可信数据"
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state="transient_failure",
                has_cache=has_existing_cache,
                directory_confirmed=True,
                expected_scope_count=len(active_courses),
                confirmed_scopes=[],
                unconfirmed_scopes=unconfirmed_scopes,
                error_code=unconfirmed_scopes[0].get("error_code") or "course_fetch_failed",
                error_message=err_msg,
            )
            fallback = _fallback_assignments_cache(cache_file, course_id)
            res = fallback or {"ok": False, "error": err_msg, "items": [], "sync_complete": False}
            res.update(
                sync_state="transient_failure",
                directory_confirmed=True,
                expected_scope_count=len(active_courses),
                confirmed_scopes=[],
                unconfirmed_scopes=unconfirmed_scopes,
                failed_courses=[s["name"] for s in unconfirmed_scopes],
                error=err_msg,
                _outcome=outcome,
                _write_cache_fn=None,
            )
            return res, False

        # Single-course failure does not blow up the whole batch: preserve cached items for failed courses
        sync_complete = not bool(failed_course_ids)
        seen_ids = set()
        unique_items = []
        for it in live_items:
            if it["id"] not in seen_ids:
                seen_ids.add(it["id"])
                unique_items.append(it)

        local_states = state_to_retention_map(load_state(username))
        items, merge_report = merge_platform_items_with_retention(
            old_items,
            unique_items,
            local_states,
            now_shanghai(),
            preserve_unseen=(
                (lambda item: str(_item_course_id(item) or "") not in succeeded_course_ids)
                if failed_course_ids
                else None
            ),
            return_report=True,
        )
        items.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))

        # Never advance fresh _ts on partial_success so cache remains stale until a complete sync.
        cache_ts = time_module.time() if sync_complete else float(old_cache.get("_ts", 0) or 0)
        cache_data = {
            "_ts": cache_ts,
            "items": items,
            "courses": courses,
            "sync_complete": sync_complete,
        }

        if failed_course_ids:
            sync_state = "partial_success"
            first_schema = schema_errors[0] if schema_errors else None
            failed_names = [s["name"] for s in unconfirmed_scopes]
            err_msg = f"部分课程同步失败（{'、'.join(failed_names[:5])}），已保留未确认课程的上次数据"
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state="partial_success",
                has_cache=True,
                directory_confirmed=True,
                expected_scope_count=len(active_courses),
                confirmed_scopes=confirmed_scopes,
                unconfirmed_scopes=unconfirmed_scopes,
                item_counts=merge_report.to_dict(),
                anomaly_code=first_schema.anomaly_code if first_schema else None,
                anomaly_message=str(first_schema) if first_schema else None,
                error_code="sync_incomplete",
                error_message=err_msg,
            )
        else:
            sync_state = "complete_empty" if len(items) == 0 else "complete_success"
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state=sync_state,
                has_cache=True,
                directory_confirmed=True,
                expected_scope_count=len(active_courses),
                confirmed_scopes=confirmed_scopes,
                unconfirmed_scopes=[],
                item_counts=merge_report.to_dict(),
            )

        filtered = [i for i in items if _matches_course(i, course_id)] if course_id else items
        result = {
            "ok": True,
            "items": filtered,
            "cached": False,
            "sync_complete": sync_complete,
            "sync_state": sync_state,
            "partial": not sync_complete,
            "failed_courses": [s["name"] for s in unconfirmed_scopes],
            "directory_confirmed": True,
            "expected_scope_count": len(active_courses),
            "confirmed_scopes": confirmed_scopes,
            "unconfirmed_scopes": unconfirmed_scopes,
            "item_counts": outcome.item_counts,
            "_outcome": outcome,
            "_write_cache_fn": lambda: write_json_file(cache_file, cache_data),
        }
        if failed_course_ids:
            result["error"] = outcome.error_message
            if schema_errors:
                result["anomaly_code"] = schema_errors[0].anomaly_code
                result["anomaly_message"] = str(schema_errors[0])
        return result, False
    finally:
        session.close()


def fetch_assignments(
    username: str,
    course_id: str = None,
    force_fetch: bool = False,
    *,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
    expected_identity=None,
    revision_check=None,
    commit_sync: bool = True,
) -> dict:
    """Fetch assignments & tests from Ketangpai, scanning active courses.

    Results are cached for 30 minutes. Pass course_id to filter.
    """
    u_dir = user_dir(username)
    token = _get_token(username)
    cache_file = u_dir / "ketangpai_cache.json"

    if not token:
        cached = _fallback_assignments_cache(cache_file, course_id)
        if cached is not None:
            cached.update(disconnected=True, need_setup=True, error="课堂派已断开，正在显示最后一次同步数据")
            return cached
        return {"ok": False, "error": "未登录，请先登录课堂派", "items": [], "need_setup": True}

    # Check file cache (never serve an incomplete partial cache as fresh)
    cached = None
    if not force_fetch and cache_file.exists():
        try:
            raw = read_json_file(cache_file, {})
            ts = raw.get("_ts", 0)
            if raw.get("sync_complete", True) is not False and time_module.time() - ts < CACHE_TTL:
                cached = raw
                logger.info(f"Using cached Ketangpai assignments ({len(raw.get('items', []))} items)")
        except Exception:
            pass

    if cached is not None:
        items = list(cached.get("items", []))
        if course_id:
            items = [i for i in items if _matches_course(i, course_id)]
        return {
            "ok": True,
            "items": items,
            "cached": True,
            "sync_complete": bool(cached.get("sync_complete", True)),
        }

    cur_attempt = http_sync.current_sync_attempt()
    if attempt_seq is None or attempt_started_at is None:
        if cur_attempt is not None:
            cur_seq = cur_attempt[0] if attempt_seq is None else attempt_seq
            cur_started = cur_attempt[1] if attempt_started_at is None else attempt_started_at
        else:
            alloc_seq, alloc_started = platform_sync.begin_sync_attempt()
            cur_seq = alloc_seq if attempt_seq is None else attempt_seq
            cur_started = alloc_started if attempt_started_at is None else attempt_started_at
    else:
        cur_seq, cur_started = attempt_seq, attempt_started_at

    initial_rev = _connection_revision(username)
    resolved_identity = _resolve_expected_identity(username, expected_identity)
    effective_rev_check = revision_check or (
        lambda: bool(_get_token(username)) and _connection_revision(username) == initial_rev
    )

    def _finalize(res_dict: dict, outcome: sync_credibility.SyncOutcome | None, write_fn):
        clean = dict(res_dict)
        clean.pop("_outcome", None)
        clean.pop("_write_cache_fn", None)
        if not commit_sync or outcome is None:
            if write_fn is not None and (outcome is None or outcome.sync_state in platform_sync.CACHE_WRITABLE_SYNC_STATES):
                write_fn()
            return clean
        commit_res = platform_sync.commit_sync_writeback(
            username,
            "ketangpai",
            attempt_seq=cur_seq,
            attempt_started_at=cur_started,
            outcome=outcome,
            write_cache_fn=write_fn,
            expected_identity=resolved_identity,
            revision_check=effective_rev_check,
            base_dir=u_dir,
        )
        if not commit_res["committed"]:
            return {
                "ok": False,
                "items": [],
                "committed": False,
                "reason": commit_res["reason"],
                "sync_state": None,
                "status": commit_res["status"],
                "_sync_committed": True,
            }
        clean.update({
            "committed": True,
            "reason": None,
            "status": commit_res["status"],
            "_sync_committed": True,
        })
        return clean

    result, auth_expired = _fetch_assignments_live(username, token, cache_file, course_id)
    if auth_expired:
        logger.info("Ketangpai token expired for %s, attempting silent reauth", username)
        try:
            new_token = _try_auto_reauth(username)
        except SchemaAnomalyError as exc:
            fallback = _fallback_assignments_cache(cache_file, course_id)
            res = (fallback or {"ok": False, "items": []}) | {
                "code": exc.anomaly_code,
                "schema_anomaly": True,
                "anomaly_code": exc.anomaly_code,
                "anomaly_message": str(exc),
                "sync_state": "schema_anomaly",
                "error": str(exc),
            }
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state="schema_anomaly",
                has_cache=cache_file.exists(),
                anomaly_code=exc.anomaly_code,
                anomaly_message=str(exc),
                error_code=exc.anomaly_code,
                error_message=str(exc),
            )
            return _finalize(res, outcome, None)
        except requests.RequestException as exc:
            fallback = _fallback_assignments_cache(cache_file, course_id)
            res = (fallback or {"ok": False, "items": []}) | {
                "code": "upstream_unavailable",
                "sync_state": "transient_failure",
                "error": str(exc),
            }
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state="transient_failure",
                has_cache=cache_file.exists(),
                error_code="upstream_unavailable",
                error_message=str(exc),
            )
            return _finalize(res, outcome, None)
        if not new_token:
            res = _needs_reauth_response(cache_file, course_id)
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state="auth_expired",
                has_cache=cache_file.exists(),
                error_code="needs_reauth",
                error_message=res.get("error") or "课堂派登录态已失效，请重新登录",
            )
            return _finalize(res, outcome, None)
        result, auth_expired = _fetch_assignments_live(username, new_token, cache_file, course_id)
        if auth_expired:
            res = _needs_reauth_response(cache_file, course_id)
            outcome = sync_credibility.SyncOutcome(
                platform="ketangpai",
                sync_state="auth_expired",
                has_cache=cache_file.exists(),
                error_code="needs_reauth",
                error_message=res.get("error") or "课堂派登录态已失效，请重新登录",
            )
            return _finalize(res, outcome, None)

    if isinstance(result, dict):
        return _finalize(result, result.get("_outcome"), result.get("_write_cache_fn"))
    return result


def _fallback_assignments_cache(cache_file, course_id):
    if not cache_file.exists():
        return None
    try:
        cached = read_json_file(cache_file, {})
        items = list(cached.get("items", []))
        if course_id:
            items = [i for i in items if _matches_course(i, course_id)]
        return {"ok": True, "items": items, "cached": True, "stale": True, "sync_complete": False}
    except Exception:
        return None


# ---- State management ----

def load_state(username: str) -> dict:
    return _state_store.load(username)


def save_state(username: str, state: dict):
    _state_store.save(username, state)


def delete_expired_hidden(username: str, expired_ids: list) -> dict:
    return _state_store.delete_expired_hidden(username, expired_ids)


def update_state(username: str, action: str, item_id: str) -> dict:
    """Apply hide/unhide/highlight/unhighlight."""
    return _state_store.update(username, action, item_id)


def update_override(username: str, item_id: str, patch=None, restore=False) -> dict:
    return _state_store.update_override(username, item_id, patch, restore)
