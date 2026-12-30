"""Zhixuemeng (智学盟) client for Tongji University.

Login flow:
  1. POST /sys/sms with {mobile, smsmode: "0"} to send verification code
  2. POST /sys/phoneLogin with {mobile, captcha} to login and get token
  3. Use X-Access-Token header for subsequent API calls
"""
import base64
import json
import logging
import re
import time as time_module
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qs

import requests
from cryptography.fernet import Fernet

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
from user_paths import user_dir, DATA_DIR

logger = logging.getLogger(__name__)

BASE_URL = settings.ZHIXUEMENG_BASE_URL
CST = timezone(timedelta(hours=8))
RETENTION_DAYS = 30
MAX_COURSE_PAGES = 10
MAX_WORK_PAGES = 10
_state_store = PlatformStateStore(
    lambda username: user_dir(username) / "zhixuemeng_state.json",
    str,
    cache_filename="zhixuemeng_cache.json",
)

KEY_FILE = DATA_DIR / ".encryption_key"
_REAL_REQUESTS_GET = requests.get
_REAL_REQUESTS_POST = requests.post
_AUTH_EXPIRED_CODES = {401, 403, "401", "403"}
_AUTH_EXPIRED_KEYWORDS = ("token", "失效", "过期", "登录", "未授权", "unauthorized", "expired")


def _http_get(session: requests.Session | None, url: str, **kwargs):
    if session is not None and requests.get is _REAL_REQUESTS_GET:
        return session.get(url, **kwargs)
    return requests.get(url, **kwargs)


def _http_post(session: requests.Session | None, url: str, **kwargs):
    if session is not None and requests.post is _REAL_REQUESTS_POST:
        return session.post(url, **kwargs)
    return requests.post(url, **kwargs)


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
            "智学盟返回非 JSON 数据，已保留上次数据",
            code="invalid_json_payload",
            detail=str(exc),
        ) from exc
    if not isinstance(data, dict):
        raise SchemaAnomalyError(
            "智学盟数据结构异常，已保留上次数据",
            code="unexpected_json_root",
        )
    return data


def _is_auth_expired_response(data: dict | None, http_status: int | None = None) -> bool:
    if http_status in (401, 403):
        return True
    if not isinstance(data, dict):
        return False
    if data.get("success") is True:
        return False
    if data.get("code") in _AUTH_EXPIRED_CODES:
        return True
    msg = str(data.get("message") or data.get("msg") or "").lower()
    return any(kw in msg for kw in _AUTH_EXPIRED_KEYWORDS)


def _get_or_create_key():
    return load_or_create_bytes(KEY_FILE, Fernet.generate_key)


def _encrypt_token(plain: str) -> str:
    f = Fernet(_get_or_create_key())
    return f.encrypt(plain.encode()).decode()


def _decrypt_token(cipher: str) -> str:
    f = Fernet(_get_or_create_key())
    return f.decrypt(cipher.encode()).decode()


def _connection_revision(username: str) -> int:
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return 0
    try:
        return int(read_json_file(config_file, {}).get("zhixuemeng_connection_revision", 0) or 0)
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


# ---- SMS ----

def send_sms(phone: str) -> dict:
    """Send SMS verification code to phone."""
    try:
        r = requests.post(
            f"{BASE_URL}/sys/sms",
            json={"mobile": phone, "smsmode": "0"},
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        data = r.json()
        if data.get("success"):
            return {"ok": True, "message": "验证码已发送"}
        return {"ok": False, "error": data.get("message", "发送失败")}
    except Exception as e:
        logger.error(f"SMS send failed: {e}")
        return {"ok": False, "error": f"发送失败: {e}"}


# ---- Login ----

def phone_login(username: str, phone: str, captcha: str) -> dict:
    """Login with phone + SMS code."""
    try:
        r = requests.post(
            f"{BASE_URL}/sys/phoneLogin",
            json={"mobile": phone, "captcha": captcha},
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        data = r.json()
        if data.get("success"):
            token = data["result"]["token"]
            _save_token(username, token)
            return {"ok": True}
        return {"ok": False, "error": data.get("message", "登录失败")}
    except Exception as e:
        logger.error(f"Phone login failed: {e}")
        return {"ok": False, "error": f"登录失败: {e}"}


def password_login(
    username: str,
    zxm_username: str,
    password: str,
    remember_password: bool = False,
    bump_revision: bool = True,
) -> dict:
    """Login with username + password.

    When remember_password=True, encrypts and stores credentials for silent token renewal.
    """
    try:
        r = requests.post(
            f"{BASE_URL}/sys/mLogin",
            json={"username": zxm_username, "password": password},
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        status = getattr(r, "status_code", 200)
        if isinstance(status, int):
            if status in (401, 403):
                return {"ok": False, "code": "needs_reauth", "needs_reauth": True, "error": "智学盟账号或密码错误"}
            if status == 429 or status >= 500:
                if not bump_revision:
                    return {"ok": False, "code": "upstream_unavailable"}
                return {"ok": False, "code": "upstream_unavailable", "error": f"智学盟服务暂时不可用 (HTTP {status})"}
            if status >= 400:
                if not bump_revision:
                    return {"ok": False, "code": "upstream_unavailable"}
                return {"ok": False, "error": f"登录失败 (HTTP {status})"}
        data = _parse_json_response(r)
        if data.get("success"):
            result_obj = data.get("result")
            token = result_obj.get("token") if isinstance(result_obj, dict) else None
            if not token:
                raise SchemaAnomalyError("智学盟登录响应缺少 token，已保留上次数据", code="schema_missing_token")
            _save_token(username, token, bump_revision=bump_revision)
            if remember_password:
                _save_credentials(username, zxm_username, password)
            else:
                _clear_saved_credentials(username)
            return {"ok": True}
        return {"ok": False, "code": "invalid_credentials", "error": data.get("message", "登录失败")}
    except auth.AccountIdentityChanged:
        raise
    except SchemaAnomalyError as exc:
        logger.warning("Zhixuemeng password login schema anomaly: %s", exc.anomaly_code)
        return {
            "ok": False,
            "code": exc.anomaly_code,
            "schema_anomaly": True,
            "error": str(exc),
        }
    except Exception as e:
        logger.error(f"Password login failed: {e}")
        if not bump_revision:
            return {"ok": False, "code": "upstream_unavailable"}
        return {"ok": False, "error": f"登录失败: {e}"}


def _save_credentials(username: str, zxm_username: str, password: str):
    config_file = user_dir(username) / "config.json"
    enc = _encrypt_token(json.dumps({"username": zxm_username, "password": password}, ensure_ascii=False))

    def update(config):
        config["zhixuemeng_credentials_encrypted"] = enc
        return config

    locked_json_update(config_file, {}, update)


def _clear_saved_credentials(username: str):
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return

    def update(config):
        config.pop("zhixuemeng_credentials_encrypted", None)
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
        enc = config.get("zhixuemeng_credentials_encrypted")
        if enc:
            payload = json.loads(_decrypt_token(enc))
            u = payload.get("username")
            p = payload.get("password")
            if u and p:
                return str(u), str(p)
    except Exception:
        pass
    return None, None


def _try_auto_reauth(username: str) -> str | None:
    """Attempt silent token renewal using encrypted saved password (if opted in)."""
    zxm_user, password = _load_saved_credentials(username)
    if not zxm_user or not password:
        return None
    res = password_login(username, zxm_user, password, remember_password=True, bump_revision=False)
    if res.get("ok"):
        return _load_token(username)
    if res.get("schema_anomaly"):
        raise SchemaAnomalyError(
            res.get("error") or "智学盟登录接口返回异常结构，已保留上次数据",
            code=res.get("code") or "schema_anomaly",
        )
    if res.get("code") == "upstream_unavailable":
        raise requests.RequestException("智学盟暂时无法刷新会话")
    return None


def _save_token(username: str, token: str, bump_revision: bool = True):
    config_file = user_dir(username) / "config.json"
    enc = _encrypt_token(token)

    def update(config):
        config["zhixuemeng_token_encrypted"] = enc
        if bump_revision:
            config["zhixuemeng_connection_revision"] = int(config.get("zhixuemeng_connection_revision", 0)) + 1
        return config

    locked_json_update(config_file, {}, update)


def _load_token(username: str) -> str | None:
    config_file = user_dir(username) / "config.json"
    if not config_file.exists():
        return None
    try:
        config = read_json_file(config_file, {})
        enc = config.get("zhixuemeng_token_encrypted")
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
            config.pop("zhixuemeng_token_encrypted", None)
            config.pop("zhixuemeng_credentials_encrypted", None)
            config["zhixuemeng_connection_revision"] = int(config.get("zhixuemeng_connection_revision", 0)) + 1
            config.pop("zhixuemeng_selected_course", None)
            return config
        locked_json_update(config_file, {}, update)


def _get_token(username: str) -> str | None:
    return _load_token(username)


def _get_zxm_username(username: str) -> str | None:
    """Extract zhixuemeng's own username from JWT token payload."""
    token = _get_token(username)
    if not token:
        return None
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (4 - len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return payload.get("username")
    except Exception:
        return None


# ---- Pagination & Course / Assignment fetching ----

class _ZxmAuthError(Exception):
    """Internal signal that Zhixuemeng rejected the current token."""


class _ZxmDirectoryError(Exception):
    """Internal signal that course directory fetch failed transiently or hit pagination cap."""

    def __init__(self, message: str, *, error_code: str = "directory_fetch_failed"):
        super().__init__(message)
        self.error_code = error_code


class _ZxmCourseError(Exception):
    """Internal signal that one course's work fetch failed transiently or mid-pagination."""

    def __init__(self, reason: str, *, error_code: str = "course_fetch_failed"):
        super().__init__(reason)
        self.reason = reason
        self.error_code = error_code


def _jeecg_has_more_pages(result_obj: dict, current_page: int, page_count: int, total_collected: int) -> bool:
    """Return True if JeecgBoot pagination metadata indicates additional pages."""
    raw_pages = result_obj.get("pages")
    if raw_pages is not None:
        try:
            pages = int(raw_pages)
            if pages > current_page:
                return True
            return False
        except (TypeError, ValueError):
            pass
    raw_total = result_obj.get("total")
    if raw_total is not None:
        try:
            total = int(raw_total)
            if total > total_collected and page_count > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _fetch_course_records(
    token: str,
    zxm_username: str,
    session: requests.Session | None = None,
) -> list[dict]:
    """Fetch paginated Zhixuemeng course list with schema and completeness validation."""
    all_records: list[dict] = []
    page = 1
    while page <= MAX_COURSE_PAGES:
        params = {"pageSize": "10000", "username": zxm_username}
        if page > 1:
            params["pageNo"] = str(page)
        try:
            r = _http_get(
                session,
                f"{BASE_URL}/edu/eduCourseUser/list",
                params=params,
                headers={"X-Access-Token": token},
                timeout=15,
            )
        except Exception as exc:
            raise _ZxmDirectoryError(f"课程目录网络异常: {exc}", error_code="directory_network_error") from exc

        http_status = getattr(r, "status_code", 200)
        if http_status in (401, 403):
            raise _ZxmAuthError(f"HTTP {http_status}")
        if isinstance(http_status, int) and http_status >= 400:
            raise _ZxmDirectoryError(f"课程列表 HTTP {http_status}", error_code=f"http_{http_status}")

        data = _parse_json_response(r)
        if not data.get("success"):
            if _is_auth_expired_response(data, http_status=http_status):
                raise _ZxmAuthError(data.get("message", "token expired"))
            raise _ZxmDirectoryError(str(data.get("message") or "课程列表请求失败"), error_code="directory_api_error")

        result_obj = data.get("result")
        if not isinstance(result_obj, dict) or "records" not in result_obj or not isinstance(result_obj["records"], list):
            raise SchemaAnomalyError("智学盟课程列表结构异常，已保留上次数据", code="schema_invalid_course_list")

        records = result_obj["records"]
        if records:
            anomaly = sync_credibility.validate_non_empty_records_schema(
                records,
                [("courseCode",)],
                entity_name="zhixuemeng_courses",
            )
            if anomaly is not None:
                raise SchemaAnomalyError(anomaly.message, code=anomaly.anomaly_code)

        all_records.extend(records)
        if not _jeecg_has_more_pages(result_obj, page, len(records), len(all_records)):
            return all_records
        if page >= MAX_COURSE_PAGES:
            raise _ZxmDirectoryError(
                f"课程列表分页超过上限({MAX_COURSE_PAGES}页)，未完整加载",
                error_code="pagination_overflow",
            )
        page += 1
    return all_records


def fetch_courses(username: str) -> dict:
    """Fetch courses for the current user (filtered by JWT username)."""
    token = _get_token(username)
    if not token:
        return {"ok": False, "error": "未登录"}
    zxm_username = _get_zxm_username(username)
    if not zxm_username:
        return {"ok": False, "error": "无法识别用户"}
    try:
        records = _fetch_course_records(token, zxm_username, session=None)
        seen = set()
        courses = []
        for rec in records:
            cc = rec.get("courseCode")
            if cc and cc not in seen:
                seen.add(cc)
                courses.append({
                    "courseCode": cc,
                    "courseName": rec.get("courseName", ""),
                    "className": rec.get("className", ""),
                    "semester": rec.get("semester_dictText", ""),
                })
        courses.sort(key=lambda c: c["courseCode"])
        return {"ok": True, "courses": courses}
    except _ZxmAuthError as e:
        return {"ok": False, "error": str(e) or "登录态已失效", "code": "needs_reauth", "needs_reauth": True}
    except SchemaAnomalyError as e:
        return {"ok": False, "error": str(e), "code": e.anomaly_code, "schema_anomaly": True}
    except Exception as e:
        logger.error(f"Fetch courses failed: {e}")
        return {"ok": False, "error": f"获取课程失败: {e}"}


def get_selected_course(username: str) -> str | None:
    """Get the saved selected course code, or auto-detect one with assignments."""
    config_file = user_dir(username) / "config.json"
    if config_file.exists():
        try:
            config = read_json_file(config_file, {})
            return config.get("zhixuemeng_selected_course")
        except Exception:
            pass
    return None


def save_selected_course(username: str, course_code: str):
    config_file = user_dir(username) / "config.json"

    def update(config):
        config["zhixuemeng_selected_course"] = course_code
        return config

    locked_json_update(config_file, {}, update)


def _semester_sort_key(semester_text: str) -> tuple:
    """Sort key for Chinese/numeric academic semester labels (higher = newer)."""
    text = str(semester_text or "").strip()
    years = [int(y) for y in re.findall(r"(20\d{2})", text)]
    max_year = max(years) if years else 0
    min_year = min(years) if years else 0
    term = 0
    if any(k in text for k in ("第二学期", "下学期", "春", "暑", "夏")):
        term = 2
    elif any(k in text for k in ("第一学期", "上学期", "秋", "冬")):
        term = 1
    else:
        m = re.search(r"[-_](\d+)\s*$", text)
        if m:
            term = int(m.group(1))
    return (max_year, min_year, term, text)


def _select_active_course_codes(records: list[dict]) -> list[str]:
    """Select course codes belonging to the latest/current semester.

    Falls back to all courses when records carry no semester metadata.
    """
    unique_records = []
    seen = set()
    for rec in records:
        cc = rec.get("courseCode")
        if cc and cc not in seen:
            seen.add(cc)
            unique_records.append(rec)

    semesters = []
    for rec in unique_records:
        sem = str(rec.get("semester_dictText") or rec.get("semester") or rec.get("term") or "").strip()
        if sem:
            semesters.append(sem)

    if not semesters:
        return [rec["courseCode"] for rec in unique_records]

    latest_sem = max(semesters, key=_semester_sort_key)
    active = []
    for rec in unique_records:
        sem = str(rec.get("semester_dictText") or rec.get("semester") or rec.get("term") or "").strip()
        if sem == latest_sem or rec.get("isCurrent") in (1, "1", True):
            active.append(rec["courseCode"])
    return active or [rec["courseCode"] for rec in unique_records]


def _infer_item_type(rec: dict) -> str:
    work_cls = str(rec.get("workCls") or "").strip()
    label = str(rec.get("workCls_dictText") or rec.get("typeName") or "").lower()
    if work_cls == "10" or any(k in label for k in ("作业", "assignment", "homework")):
        return "assignment"
    if work_cls == "20" or any(k in label for k in ("测验", "测试", "问卷", "quiz")):
        return "quiz"
    if work_cls == "30" or any(k in label for k in ("考试", "exam")):
        return "exam"
    if any(k in label for k in ("签到", "考勤", "checkin")):
        return "checkin"
    if any(k in label for k in ("资料", "课件", "视频", "学习", "material")):
        return "material"
    if any(k in label for k in ("通知", "公告", "notice")):
        return "notice"
    return "assignment" if not label else "other"


def _parse_remote_status(rec: dict) -> str:
    for bool_field in ("submitted", "isSubmit", "isSubmitted", "isFinish", "completed"):
        if bool_field in rec and rec[bool_field] is not None:
            val = rec[bool_field]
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

    submitted_vals = {"submitted", "graded", "completed", "done", "已提交", "已批改", "已完成", "待批改"}
    pending_vals = {"pending", "unsubmitted", "unfinished", "returned", "未提交", "未完成", "待提交", "已退回"}
    for field in ("submitStatus", "finishStatus", "stuWorkStatus", "workStatus", "status"):
        if field not in rec or rec[field] is None:
            continue
        val = rec[field]
        if isinstance(val, int):
            if val == 0:
                return "pending"
            if val in (1, 2):
                return "submitted"
            continue
        s = str(val).strip().lower()
        if s in submitted_vals:
            return "submitted"
        if s in pending_vals:
            return "pending"
        if s.isdigit():
            n = int(s)
            if n == 0:
                return "pending"
            if n in (1, 2):
                return "submitted"

    return "pending"


def _parse_assignment(rec, course_code_used, now: datetime | None = None):
    """Parse a single assignment record into unified format.

    Retains expired items within the 30-day retention window instead of dropping endTime < now.
    """
    raw_id = rec.get("id")
    if raw_id is None or str(raw_id).strip() == "":
        raise SchemaAnomalyError(
            "智学盟作业记录缺少 id 字段，已保留上次数据",
            code="schema_missing_id",
        )

    title = rec.get("title") or "未命名作业"
    end_time_str = rec.get("endTime") or ""
    due_str = ""
    due_ts = None

    now_cst = now.astimezone(CST) if now and now.tzinfo else (now.replace(tzinfo=CST) if now else datetime.now(CST))
    retention_cutoff = now_cst - timedelta(days=RETENTION_DAYS)

    if end_time_str:
        try:
            dt = datetime.strptime(end_time_str, "%Y-%m-%d %H:%M:%S")
            dt = dt.replace(tzinfo=CST)
            if dt < retention_cutoff:
                return None
            due_ts = dt
            due_str = dt.strftime("%m-%d %H:%M")
        except ValueError:
            pass

    course_name = rec.get("courseName", "")
    item_type = _infer_item_type(rec)
    remote_status = _parse_remote_status(rec)

    return {
        "id": f"zxm_{raw_id}",
        "title": title,
        "course": course_name,
        "course_id": str(course_code_used),
        "due_str": due_str,
        "due_ts": due_ts.isoformat() if due_ts else None,
        "type": rec.get("workCls_dictText", "作业"),
        "type_raw": "assignment",
        "item_type": item_type,
        "remote_status": remote_status,
        "url": f"https://h5.zhixuemeng.com/#/pages/class/banji_bjzy?courseCode={course_code_used}",
    }


def _scan_course(
    token,
    course_code,
    session: requests.Session | None = None,
    *,
    raise_on_error: bool = False,
):
    """Fetch one complete course result across bounded pages; ``None`` means not trustworthy."""
    collected_items: list[dict] = []
    total_raw_records = 0
    page = 1

    try:
        while page <= MAX_WORK_PAGES:
            params = {"courseCode": course_code, "workCls": "10", "pageSize": "10000"}
            if page > 1:
                params["pageNo"] = str(page)
            r = _http_get(
                session,
                f"{BASE_URL}/edu/eduCourseWork/todoList",
                params=params,
                headers={"X-Access-Token": token},
                timeout=15,
            )
            http_status = getattr(r, "status_code", 200)
            if http_status in (401, 403):
                raise _ZxmAuthError(f"HTTP {http_status}")
            if isinstance(http_status, int) and http_status >= 400:
                raise _ZxmCourseError(
                    f"第 {page} 页返回 HTTP {http_status}" if page > 1 else f"HTTP {http_status}",
                    error_code="pagination_failed" if page > 1 else f"http_{http_status}",
                )
            data = _parse_json_response(r)
            if not data.get("success"):
                if _is_auth_expired_response(data, http_status=http_status):
                    raise _ZxmAuthError(data.get("message", "token expired"))
                raise _ZxmCourseError(
                    str(data.get("message") or (f"第 {page} 页获取失败" if page > 1 else "课程作业请求失败")),
                    error_code="pagination_failed" if page > 1 else "course_api_error",
                )

            result_obj = data.get("result")
            if not isinstance(result_obj, dict) or "records" not in result_obj or not isinstance(result_obj["records"], list):
                raise SchemaAnomalyError("智学盟课程作业列表结构异常，已保留上次数据", code="schema_invalid_work_list")

            records = result_obj["records"]
            if records:
                anomaly = sync_credibility.validate_non_empty_records_schema(
                    records,
                    [("id",), ("title",)],
                    entity_name="zhixuemeng_works",
                )
                if anomaly is not None:
                    raise SchemaAnomalyError(anomaly.message, code=anomaly.anomaly_code)

            total_raw_records += len(records)
            for rec in records:
                parsed = _parse_assignment(rec, course_code)
                if parsed is not None:
                    collected_items.append(parsed)

            if not _jeecg_has_more_pages(result_obj, page, len(records), total_raw_records):
                return collected_items
            if page >= MAX_WORK_PAGES:
                raise _ZxmCourseError(
                    f"课程分页超过上限({MAX_WORK_PAGES}页)，数据未完整加载",
                    error_code="pagination_overflow",
                )
            page += 1
        return collected_items
    except _ZxmAuthError:
        raise
    except (SchemaAnomalyError, _ZxmCourseError):
        if raise_on_error:
            raise
        return None
    except Exception as e:
        logger.warning(f"Failed to scan course {course_code}: {e}")
        if raise_on_error:
            raise _ZxmCourseError(
                f"第 {page} 页请求异常: {e}" if page > 1 else f"请求异常: {e}",
                error_code="pagination_failed" if page > 1 else "course_network_error",
            ) from e
        return None


CACHE_TTL = settings.ZHIXUEMENG_CACHE_TTL_SECONDS  # 30 minutes


def _item_course_code(item):
    cid = item.get("course_id")
    if cid is not None and str(cid).strip():
        return str(cid).strip()
    url = item.get("url") or ""
    return parse_qs(url.split("?", 1)[-1]).get("courseCode", [None])[0]


def _matches_course(item: dict, course_code: str) -> bool:
    code_str = str(course_code)
    if str(item.get("course_id") or "") == code_str:
        return True
    url = item.get("url") or ""
    return url.endswith(f"courseCode={code_str}") or f"courseCode={code_str}&" in url


def _needs_reauth_response(cache_file, zxm_username, course_code, error: str = "智学盟登录态已失效，请重新登录") -> dict:
    fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code, allow_any_user=True)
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


def _fetch_assignments_live(
    username: str,
    token: str,
    zxm_username: str,
    cache_file,
    course_code: str | None,
) -> tuple[dict | None, bool]:
    session = requests.Session()
    try:
        has_existing_cache = cache_file.exists()
        try:
            records = _fetch_course_records(token, zxm_username, session=session)
            course_codes = _select_active_course_codes(records)
        except _ZxmAuthError:
            return None, True
        except SchemaAnomalyError as exc:
            logger.warning("Zhixuemeng course list schema anomaly: %s", exc.anomaly_code)
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="schema_anomaly",
                has_cache=has_existing_cache,
                directory_confirmed=False,
                expected_scope_count=None,
                anomaly_code=exc.anomaly_code,
                anomaly_message=str(exc),
                error_code=exc.anomaly_code,
                error_message=str(exc),
            )
            fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code)
            res = fallback or {"ok": False, "error": str(exc), "items": []}
            res.update(
                sync_state="schema_anomaly",
                schema_anomaly=True,
                code=exc.anomaly_code,
                anomaly_code=exc.anomaly_code,
                anomaly_message=str(exc),
                directory_confirmed=False,
                expected_scope_count=None,
                error=str(exc),
                _outcome=outcome,
                _write_cache_fn=None,
            )
            return res, False
        except Exception as exc:
            logger.warning("Zhixuemeng course list failed: error_type=%s", type(exc).__name__)
            err_code = getattr(exc, "error_code", "directory_fetch_failed")
            err_msg = str(exc) or "获取课程列表失败"
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="transient_failure",
                has_cache=has_existing_cache,
                directory_confirmed=False,
                expected_scope_count=None,
                error_code=err_code,
                error_message=err_msg,
            )
            fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code)
            res = fallback or {"ok": False, "error": "获取课程列表失败", "items": []}
            res.update(
                sync_state="transient_failure",
                code=err_code,
                directory_confirmed=False,
                expected_scope_count=None,
                error=err_msg,
                _outcome=outcome,
                _write_cache_fn=None,
            )
            return res, False

        course_name_map: dict[str, str] = {}
        for rec in records:
            cc = rec.get("courseCode")
            if cc and str(cc) not in course_name_map:
                course_name_map[str(cc)] = str(rec.get("courseName") or cc)

        logger.info(f"Scanning {len(course_codes)} active courses for assignments...")

        live_items: list[dict] = []
        verified_courses: set[str] = set()
        failed_courses: list[str] = []
        confirmed_scopes: list[dict] = []
        unconfirmed_scopes: list[dict] = []
        schema_errors: list[SchemaAnomalyError] = []

        for cc in course_codes:
            cc_str = str(cc)
            cname = course_name_map.get(cc_str) or cc_str
            try:
                try:
                    course_items = _scan_course(token, cc, session=session, raise_on_error=True)
                except TypeError:
                    try:
                        course_items = _scan_course(token, cc, session=session)
                    except TypeError:
                        course_items = _scan_course(token, cc)
            except _ZxmAuthError:
                return None, True
            except SchemaAnomalyError as exc:
                schema_errors.append(exc)
                failed_courses.append(cc_str)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=cc_str,
                        name=cname,
                        status="unconfirmed",
                        reason=str(exc),
                        error_code=exc.anomaly_code,
                    ).to_dict()
                )
                continue
            except _ZxmCourseError as exc:
                failed_courses.append(cc_str)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=cc_str,
                        name=cname,
                        status="unconfirmed",
                        reason=exc.reason,
                        error_code=exc.error_code,
                    ).to_dict()
                )
                continue

            if course_items is None:
                failed_courses.append(cc_str)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=cc_str,
                        name=cname,
                        status="unconfirmed",
                        reason="课程作业获取失败",
                        error_code="course_fetch_failed",
                    ).to_dict()
                )
            else:
                verified_courses.add(cc_str)
                confirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=cc_str,
                        name=cname,
                        status="confirmed",
                    ).to_dict()
                )
                live_items.extend(course_items)

        # If every active course failed (0 verified), protect existing cache untouched.
        if failed_courses and not verified_courses:
            all_schema = len(schema_errors) == len(failed_courses) and len(schema_errors) > 0
            if all_schema:
                first_exc = schema_errors[0]
                outcome = sync_credibility.SyncOutcome(
                    platform="zhixuemeng",
                    sync_state="schema_anomaly",
                    has_cache=has_existing_cache,
                    directory_confirmed=True,
                    expected_scope_count=len(course_codes),
                    confirmed_scopes=[],
                    unconfirmed_scopes=unconfirmed_scopes,
                    anomaly_code=first_exc.anomaly_code,
                    anomaly_message=str(first_exc),
                    error_code=first_exc.anomaly_code,
                    error_message=str(first_exc),
                )
                fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code)
                res = fallback or {"ok": False, "error": str(first_exc), "items": [], "sync_complete": False}
                res.update(
                    sync_state="schema_anomaly",
                    schema_anomaly=True,
                    code=first_exc.anomaly_code,
                    anomaly_code=first_exc.anomaly_code,
                    anomaly_message=str(first_exc),
                    directory_confirmed=True,
                    expected_scope_count=len(course_codes),
                    confirmed_scopes=[],
                    unconfirmed_scopes=unconfirmed_scopes,
                    failed_courses=[s["name"] for s in unconfirmed_scopes],
                    error=str(first_exc),
                    _outcome=outcome,
                    _write_cache_fn=None,
                )
                return res, False

            err_msg = "课程作业同步不完整，已保留上次可信数据"
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="transient_failure",
                has_cache=has_existing_cache,
                directory_confirmed=True,
                expected_scope_count=len(course_codes),
                confirmed_scopes=[],
                unconfirmed_scopes=unconfirmed_scopes,
                error_code=unconfirmed_scopes[0].get("error_code") or "course_fetch_failed",
                error_message=err_msg,
            )
            fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code)
            res = fallback or {"ok": False, "error": err_msg, "items": [], "sync_complete": False}
            res.update(
                sync_state="transient_failure",
                directory_confirmed=True,
                expected_scope_count=len(course_codes),
                confirmed_scopes=[],
                unconfirmed_scopes=unconfirmed_scopes,
                failed_courses=[s["name"] for s in unconfirmed_scopes],
                error=err_msg,
                _outcome=outcome,
                _write_cache_fn=None,
            )
            return res, False

        old_cache = read_json_file(cache_file, {})
        old_items = old_cache.get("items", [])
        if not isinstance(old_items, list):
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="schema_anomaly",
                has_cache=has_existing_cache,
                anomaly_code="corrupt_local_cache",
                anomaly_message="智学盟缓存结构异常",
                error_code="corrupt_local_cache",
                error_message="智学盟缓存结构异常",
            )
            return {
                "ok": False,
                "error": "智学盟缓存结构异常",
                "items": [],
                "sync_state": "schema_anomaly",
                "_outcome": outcome,
                "_write_cache_fn": None,
            }, False
        if old_cache.get("_user") not in (None, zxm_username):
            old_items = []

        local_states = state_to_retention_map(load_state(username))
        items, merge_report = merge_platform_items_with_retention(
            old_items,
            live_items,
            local_states,
            now_shanghai(),
            preserve_unseen=(
                (lambda item: str(_item_course_code(item) or "") not in verified_courses)
                if failed_courses
                else None
            ),
            return_report=True,
        )
        items.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))
        logger.info(f"Fetched {len(items)} assignments from {len(course_codes)} courses")

        courses = [
            {
                "courseCode": rec.get("courseCode"),
                "courseName": rec.get("courseName", ""),
                "className": rec.get("className", ""),
                "semester": rec.get("semester_dictText", ""),
            }
            for rec in records
            if rec.get("courseCode")
        ]
        sync_complete = not bool(failed_courses)
        # Never advance fresh _ts on partial_success so cache remains stale until a complete sync.
        cache_ts = time_module.time() if sync_complete else float(old_cache.get("_ts", 0) or 0)
        cache_data = {
            "_ts": cache_ts,
            "_user": zxm_username,
            "items": items,
            "courses": list({c["courseCode"]: c for c in courses}.values()),
            "sync_complete": sync_complete,
        }

        if failed_courses:
            sync_state = "partial_success"
            first_schema = schema_errors[0] if schema_errors else None
            failed_names = [s["name"] for s in unconfirmed_scopes]
            err_msg = f"部分课程同步失败（{'、'.join(failed_names[:5])}），已保留未确认课程的上次数据"
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="partial_success",
                has_cache=True,
                directory_confirmed=True,
                expected_scope_count=len(course_codes),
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
                platform="zhixuemeng",
                sync_state=sync_state,
                has_cache=True,
                directory_confirmed=True,
                expected_scope_count=len(course_codes),
                confirmed_scopes=confirmed_scopes,
                unconfirmed_scopes=[],
                item_counts=merge_report.to_dict(),
            )

        filtered = [i for i in items if _matches_course(i, course_code)] if course_code else items
        result = {
            "ok": True,
            "items": filtered,
            "cached": False,
            "sync_complete": sync_complete,
            "sync_state": sync_state,
            "directory_confirmed": True,
            "expected_scope_count": len(course_codes),
            "confirmed_scopes": confirmed_scopes,
            "unconfirmed_scopes": unconfirmed_scopes,
            "item_counts": outcome.item_counts,
            "_outcome": outcome,
            "_write_cache_fn": lambda: write_json_file(cache_file, cache_data),
        }
        if failed_courses:
            result.update(
                partial=True,
                failed_courses=[s["name"] for s in unconfirmed_scopes],
                error=outcome.error_message,
            )
            if schema_errors:
                result["anomaly_code"] = schema_errors[0].anomaly_code
                result["anomaly_message"] = str(schema_errors[0])
        return result, False
    finally:
        session.close()


def fetch_assignments(
    username: str,
    course_code: str = None,
    force_fetch: bool = False,
    *,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
    expected_identity=None,
    revision_check=None,
    commit_sync: bool = True,
) -> dict:
    """Fetch assignments from zhixuemeng, scanning active/current semester courses.

    Results are cached for 30 minutes. Pass course_code to filter.
    """
    u_dir = user_dir(username)
    cache_file = u_dir / "zhixuemeng_cache.json"
    token = _get_token(username)
    if not token:
        cached = _fallback_assignments_cache(cache_file, None, course_code, allow_any_user=True)
        if cached is not None:
            cached.update(disconnected=True, need_setup=True, error="智学盟已断开，正在显示最后一次同步数据")
            return cached
        return {"ok": False, "error": "未登录，请先登录智学盟", "items": [], "need_setup": True}

    cached = None
    zxm_username = _get_zxm_username(username)
    if not zxm_username:
        return {
            "ok": False,
            "error": "无法识别用户",
            "items": [],
            "code": "needs_reauth",
            "needs_reauth": True,
            "sync_state": "auth_expired",
        }

    if cache_file.exists():
        try:
            raw = read_json_file(cache_file, {})
            ts = raw.get("_ts", 0)
            if (
                not force_fetch
                and raw.get("_user") == zxm_username
                and raw.get("sync_complete", True) is not False
                and time_module.time() - ts < CACHE_TTL
            ):
                cached = raw
                logger.info(f"Using cached assignments ({len(raw.get('items', []))} items)")
        except Exception:
            pass

    if cached is not None:
        items = cached.get("items", [])
        if course_code:
            items = [i for i in items if _matches_course(i, course_code)]
        return {"ok": True, "items": items, "cached": True, "sync_complete": bool(cached.get("sync_complete", True))}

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
            "zhixuemeng",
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

    result, auth_expired = _fetch_assignments_live(username, token, zxm_username, cache_file, course_code)
    if auth_expired:
        logger.info("Zhixuemeng token expired for %s, attempting silent reauth", username)
        try:
            new_token = _try_auto_reauth(username)
        except SchemaAnomalyError as exc:
            fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code)
            res = (fallback or {"ok": False, "items": []}) | {
                "code": exc.anomaly_code,
                "schema_anomaly": True,
                "anomaly_code": exc.anomaly_code,
                "anomaly_message": str(exc),
                "sync_state": "schema_anomaly",
                "error": str(exc),
            }
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="schema_anomaly",
                has_cache=cache_file.exists(),
                anomaly_code=exc.anomaly_code,
                anomaly_message=str(exc),
                error_code=exc.anomaly_code,
                error_message=str(exc),
            )
            return _finalize(res, outcome, None)
        except requests.RequestException as exc:
            fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code)
            res = (fallback or {"ok": False, "items": []}) | {
                "code": "upstream_unavailable",
                "sync_state": "transient_failure",
                "error": str(exc),
            }
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="transient_failure",
                has_cache=cache_file.exists(),
                error_code="upstream_unavailable",
                error_message=str(exc),
            )
            return _finalize(res, outcome, None)
        if not new_token:
            res = _needs_reauth_response(cache_file, zxm_username, course_code)
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="auth_expired",
                has_cache=cache_file.exists(),
                error_code="needs_reauth",
                error_message=res.get("error") or "智学盟登录态已失效，请重新登录",
            )
            return _finalize(res, outcome, None)
        new_zxm_user = _get_zxm_username(username) or zxm_username
        result, auth_expired = _fetch_assignments_live(username, new_token, new_zxm_user, cache_file, course_code)
        if auth_expired:
            res = _needs_reauth_response(cache_file, new_zxm_user, course_code)
            outcome = sync_credibility.SyncOutcome(
                platform="zhixuemeng",
                sync_state="auth_expired",
                has_cache=cache_file.exists(),
                error_code="needs_reauth",
                error_message=res.get("error") or "智学盟登录态已失效，请重新登录",
            )
            return _finalize(res, outcome, None)

    if isinstance(result, dict):
        return _finalize(result, result.get("_outcome"), result.get("_write_cache_fn"))
    return result


def _fallback_assignments_cache(cache_file, zxm_username, course_code, allow_any_user=False):
    if not cache_file.exists():
        return None
    try:
        cached = read_json_file(cache_file, {})
        if not allow_any_user and cached.get("_user") not in (None, zxm_username):
            return None
        items = list(cached.get("items", []))
        if course_code:
            items = [item for item in items if _matches_course(item, course_code)]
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


def update_state(username: str, action: str, item_id) -> dict:
    """Apply hide/unhide/highlight/unhighlight."""
    return _state_store.update(username, action, item_id)


def update_override(username: str, item_id, patch=None, restore=False) -> dict:
    return _state_store.update_override(username, item_id, patch, restore)
