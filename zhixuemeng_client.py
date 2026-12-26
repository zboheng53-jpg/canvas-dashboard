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

import requests
from cryptography.fernet import Fernet

import auth
import settings
from platform_state import PlatformStateStore, filter_retention_candidates, state_to_retention_map
from platforms.base import merge_platform_items_with_retention
from storage import load_or_create_bytes, locked_json_update, read_json_file, write_json_file
from time_semantics import now_shanghai
from user_paths import user_dir, DATA_DIR

logger = logging.getLogger(__name__)

BASE_URL = settings.ZHIXUEMENG_BASE_URL
CST = timezone(timedelta(hours=8))
RETENTION_DAYS = 30
_state_store = PlatformStateStore(lambda username: user_dir(username) / "zhixuemeng_state.json", str, cache_filename="zhixuemeng_cache.json")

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
        data = r.json()
        if data.get("success"):
            token = data["result"]["token"]
            _save_token(username, token, bump_revision=bump_revision)
            if remember_password:
                _save_credentials(username, zxm_username, password)
            else:
                _clear_saved_credentials(username)
            return {"ok": True}
        return {"ok": False, "error": data.get("message", "登录失败")}
    except auth.AccountIdentityChanged:
        raise
    except Exception as e:
        logger.error(f"Password login failed: {e}")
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
        try:
            locked_json_update(config_file, {}, update)
        except Exception:
            pass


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


# ---- Course / Assignment fetching ----

def fetch_courses(username: str) -> dict:
    """Fetch courses for the current user (filtered by JWT username)."""
    token = _get_token(username)
    if not token:
        return {"ok": False, "error": "未登录"}
    zxm_username = _get_zxm_username(username)
    if not zxm_username:
        return {"ok": False, "error": "无法识别用户"}
    try:
        r = requests.get(
            f"{BASE_URL}/edu/eduCourseUser/list",
            params={"pageSize": "10000", "username": zxm_username},
            headers={"X-Access-Token": token},
            timeout=15,
        )
        data = r.json()
        if data.get("success"):
            records = data["result"]["records"]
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
        return {"ok": False, "error": data.get("message", "获取课程失败")}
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
    title = rec.get("title", "未命名作业")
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
    raw_id = rec.get("id", "")
    item_type = _infer_item_type(rec)
    remote_status = _parse_remote_status(rec)

    return {
        "id": f"zxm_{raw_id}",
        "title": title,
        "course": course_name,
        "due_str": due_str,
        "due_ts": due_ts.isoformat() if due_ts else None,
        "type": rec.get("workCls_dictText", "作业"),
        "type_raw": "assignment",
        "item_type": item_type,
        "remote_status": remote_status,
        "url": f"https://h5.zhixuemeng.com/#/pages/class/banji_bjzy?courseCode={course_code_used}",
    }


class _ZxmAuthError(Exception):
    """Internal signal that Zhixuemeng rejected the current token."""


def _scan_course(token, course_code, session: requests.Session | None = None):
    """Fetch one complete course result; ``None`` means it was not trustworthy."""
    try:
        r = _http_get(
            session,
            f"{BASE_URL}/edu/eduCourseWork/todoList",
            params={"courseCode": course_code, "workCls": "10", "pageSize": "10000"},
            headers={"X-Access-Token": token},
            timeout=15,
        )
        http_status = getattr(r, "status_code", 200)
        if http_status in (401, 403):
            raise _ZxmAuthError(f"HTTP {http_status}")
        data = r.json()
        if data.get("success"):
            return [p for p in (_parse_assignment(rec, course_code) for rec in data["result"]["records"]) if p is not None]
        if _is_auth_expired_response(data, http_status=http_status):
            raise _ZxmAuthError(data.get("message", "token expired"))
    except _ZxmAuthError:
        raise
    except Exception as e:
        logger.warning(f"Failed to scan course {course_code}: {e}")
    return None


CACHE_TTL = settings.ZHIXUEMENG_CACHE_TTL_SECONDS  # 30 minutes


def _needs_reauth_response(cache_file, zxm_username, course_code, error: str = "智学盟登录态已失效，请重新登录") -> dict:
    fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code, allow_any_user=True)
    if fallback is not None:
        fallback.update(code="needs_reauth", needs_reauth=True, error=error)
        return fallback
    return {
        "ok": False,
        "error": error,
        "items": [],
        "code": "needs_reauth",
        "needs_reauth": True,
    }


def _fetch_assignments_live(username: str, token: str, zxm_username: str, cache_file, course_code: str | None) -> tuple[dict | None, bool]:
    session = requests.Session()
    try:
        try:
            r = _http_get(
                session,
                f"{BASE_URL}/edu/eduCourseUser/list",
                params={"pageSize": "10000", "username": zxm_username},
                headers={"X-Access-Token": token},
                timeout=15,
            )
            http_status = getattr(r, "status_code", 200)
            if http_status in (401, 403):
                return None, True
            data = r.json()
            if not data.get("success"):
                if _is_auth_expired_response(data, http_status=http_status):
                    return None, True
                return {"ok": False, "error": "获取课程列表失败", "items": []}, False

            records = data["result"]["records"]
            course_codes = _select_active_course_codes(records)
        except Exception as e:
            logger.error(f"Failed to fetch course list: {e}")
            return {"ok": False, "error": f"获取课程列表失败: {e}", "items": []}, False

        logger.info(f"Scanning {len(course_codes)} active courses for assignments...")

        items = []
        complete = True
        for cc in course_codes:
            try:
                course_items = _scan_course(token, cc, session=session)
            except TypeError:
                # Backward-compatible with tests monkeypatching _scan_course(token, course_code)
                course_items = _scan_course(token, cc)
            except _ZxmAuthError:
                return None, True
            if course_items is None:
                complete = False
            else:
                items.extend(course_items)

        if not complete:
            fallback = _fallback_assignments_cache(cache_file, zxm_username, course_code)
            if fallback is not None:
                return fallback, False
            return {"ok": False, "error": "课程作业同步不完整，已保留上次可信数据", "items": [], "sync_complete": False}, False

        old_items = []
        if cache_file.exists():
            try:
                old_cache = read_json_file(cache_file, {})
                if (
                    isinstance(old_cache, dict)
                    and isinstance(old_cache.get("items"), list)
                    and (not old_cache.get("_user") or old_cache.get("_user") == zxm_username)
                ):
                    old_items = list(old_cache["items"])
            except Exception:
                old_items = []

        local_states = state_to_retention_map(load_state(username))
        items = merge_platform_items_with_retention(
            filter_retention_candidates(old_items, items),
            items,
            local_states,
            now_shanghai(),
        )
        items.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))
        logger.info(f"Fetched {len(items)} assignments from {len(course_codes)} courses")

        courses = [{"courseCode": rec.get("courseCode"), "courseName": rec.get("courseName", ""),
                    "className": rec.get("className", ""), "semester": rec.get("semester_dictText", "")}
                   for rec in records if rec.get("courseCode")]
        cache_data = {"_ts": time_module.time(), "_user": zxm_username, "items": items,
                      "courses": list({c["courseCode"]: c for c in courses}.values()), "sync_complete": True}
        write_json_file(cache_file, cache_data)

        filtered = [i for i in items if i.get("url", "").endswith(f"courseCode={course_code}")] if course_code else items
        return {"ok": True, "items": filtered, "cached": False, "sync_complete": True}, False
    finally:
        session.close()


def fetch_assignments(username: str, course_code: str = None, force_fetch: bool = False) -> dict:
    """Fetch assignments from zhixuemeng, scanning active/current semester courses.

    Results are cached for 30 minutes. Pass course_code to filter.
    """
    token = _get_token(username)
    if not token:
        cache_file = user_dir(username) / "zhixuemeng_cache.json"
        cached = _fallback_assignments_cache(cache_file, None, course_code, allow_any_user=True)
        if cached is not None:
            cached.update(disconnected=True, need_setup=True, error="智学盟已断开，正在显示最后一次同步数据")
            return cached
        return {"ok": False, "error": "未登录，请先登录智学盟", "items": [], "need_setup": True}

    cached = None
    zxm_username = _get_zxm_username(username)
    if not zxm_username:
        return {"ok": False, "error": "无法识别用户", "items": [], "code": "needs_reauth", "needs_reauth": True}

    cache_file = user_dir(username) / "zhixuemeng_cache.json"
    if cache_file.exists():
        try:
            raw = read_json_file(cache_file, {})
            ts = raw.get("_ts", 0)
            if not force_fetch and raw.get("_user") == zxm_username and time_module.time() - ts < CACHE_TTL:
                cached = raw
                logger.info(f"Using cached assignments ({len(raw.get('items', []))} items)")
        except Exception:
            pass

    if cached is not None:
        items = cached.get("items", [])
        if course_code:
            items = [i for i in items if i.get("url", "").endswith(f"courseCode={course_code}")]
        return {"ok": True, "items": items, "cached": True, "sync_complete": bool(cached.get("sync_complete", True))}

    result, auth_expired = _fetch_assignments_live(username, token, zxm_username, cache_file, course_code)
    if auth_expired:
        logger.info("Zhixuemeng token expired for %s, attempting silent reauth", username)
        new_token = _try_auto_reauth(username)
        if not new_token:
            return _needs_reauth_response(cache_file, zxm_username, course_code)
        new_zxm_user = _get_zxm_username(username) or zxm_username
        result, auth_expired = _fetch_assignments_live(username, new_token, new_zxm_user, cache_file, course_code)
        if auth_expired:
            return _needs_reauth_response(cache_file, new_zxm_user, course_code)

    return result


def _fallback_assignments_cache(cache_file, zxm_username, course_code, allow_any_user=False):
    if not cache_file.exists():
        return None
    try:
        cached = read_json_file(cache_file, {})
        if not allow_any_user and cached.get("_user") != zxm_username:
            return None
        items = list(cached.get("items", []))
        if course_code:
            items = [item for item in items if item.get("url", "").endswith(f"courseCode={course_code}")]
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
