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

import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import auth
import settings
from platform_state import PlatformStateStore, filter_retention_candidates, state_to_retention_map
from platforms.base import merge_platform_items_with_retention
from storage import load_or_create_bytes, locked_json_update, read_json_file, write_json_file
from time_semantics import now_shanghai
from user_paths import DATA_DIR, user_dir

logger = logging.getLogger(__name__)

BASE_URL = settings.KETANGPAI_BASE_URL
WEB_URL = settings.KETANGPAI_WEB_URL
CST = timezone(timedelta(hours=8))
_state_store = PlatformStateStore(lambda username: user_dir(username) / "ketangpai_state.json", str, cache_filename="ketangpai_cache.json")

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
        data = r.json()
        if data.get("status") == 1:
            token = data["data"]["token"]
            _save_token(username, token, bump_revision=bump_revision)
            if remember_password:
                _save_credentials(username, account, password)
            else:
                _clear_saved_credentials(username)
            return {"ok": True}
        return {"ok": False, "error": data.get("message", "登录失败")}
    except auth.AccountIdentityChanged:
        raise
    except Exception as e:
        logger.error(f"Ketangpai password login failed: {e}")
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
        try:
            locked_json_update(config_file, {}, update)
        except Exception:
            pass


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
        data = r.json()
        if data.get("status") == 1:
            raw_lists = data.get("data", {}).get("lists", [])
            raw_top = data.get("data", {}).get("toplists", [])
            seen = set()
            courses = []
            for item in raw_top + raw_lists:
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
        return {"ok": False, "error": data.get("message", "获取课程失败")}
    except Exception as e:
        logger.error(f"Fetch ketangpai courses failed: {e}")
        return {"ok": False, "error": f"获取课程失败: {e}"}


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
    title = rec.get("title", "未命名作业")
    raw_id = rec.get("id", "")
    endtime = rec.get("endtime")
    mstatus = rec.get("mstatus", 0)

    is_submitted = _is_homework_completed(rec)
    remote_status = "submitted" if is_submitted else "pending"

    due_str, due_date, due_ts = _parse_ketangpai_time(endtime)

    return {
        "id": f"ktp_hw_{raw_id}",
        "title": title,
        "course": course_name,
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
    title = rec.get("title", "随堂测试")
    raw_id = rec.get("id", "")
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


def _scan_course_content(
    token: str,
    course_id: str,
    course_name: str,
    content_type: int,
    session: requests.Session | None = None,
) -> list[dict] | None:
    """Fetch homework or tests for one course. Raises _KetangpaiAuthError on token expiry."""
    items = []
    page = 1
    max_pages = 5

    while page <= max_pages:
        try:
            payload = {
                "courseid": course_id,
                "courserole": 0,
                "contenttype": content_type,
                "dirid": "0",
                "lessonlink": [],
                "desc": "3",
                "page": page,
                "limit": 50,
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
            data = r.json()
            if data.get("status") != 1:
                if _is_auth_expired_response(data, http_status=http_status):
                    raise _KetangpaiAuthError(data.get("message", "token expired"))
                return None
            records = data.get("data", {}).get("list") or data.get("data", {}).get("lists") or []
            for rec in records:
                parsed = _parse_assignment(rec, course_id, course_name) if content_type == 4 else _parse_test(rec, course_id, course_name)
                if parsed is not None:
                    items.append(parsed)

            page_total = data.get("data", {}).get("pageTotal", 1)
            if page >= page_total:
                break
            page += 1
        except _KetangpaiAuthError:
            raise
        except Exception as e:
            logger.warning(f"Failed to scan course {course_id} content {content_type}: {e}")
            return None

    return items


CACHE_TTL = 30 * 60  # 30 minutes


def _needs_reauth_response(cache_file, course_id, error: str = "课堂派登录态已失效，请重新登录") -> dict:
    fallback = _fallback_assignments_cache(cache_file, course_id)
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


def _fetch_assignments_live(username: str, token: str, cache_file, course_id: str | None) -> tuple[dict | None, bool]:
    """Perform one live fetch pass with a shared Session.

    Returns (result_dict, auth_expired).
    """
    session = requests.Session()
    try:
        courses_res = fetch_courses(username, session=session, token=token)
        if not courses_res.get("ok"):
            if courses_res.get("needs_reauth") or courses_res.get("code") == "needs_reauth":
                return None, True
            fallback = _fallback_assignments_cache(cache_file, course_id)
            if fallback is not None:
                return fallback, False
            return {"ok": False, "error": courses_res.get("error", "获取课程列表失败"), "items": []}, False

        courses = courses_res.get("courses", [])
        old_items = []
        if cache_file.exists():
            try:
                old_cache = read_json_file(cache_file, {})
                if isinstance(old_cache, dict) and isinstance(old_cache.get("items"), list):
                    old_items = list(old_cache["items"])
            except Exception:
                old_items = []

        if not courses:
            local_states = state_to_retention_map(load_state(username))
            retained = merge_platform_items_with_retention(
                filter_retention_candidates(old_items, []),
                [],
                local_states,
                now_shanghai(),
            )
            retained.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))
            write_json_file(cache_file, {"_ts": time_module.time(), "items": retained, "courses": [], "sync_complete": True})
            filtered = [i for i in retained if f"courseId={course_id}" in i.get("url", "")] if course_id else retained
            return {"ok": True, "items": filtered, "cached": False, "sync_complete": True}, False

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

        items = []
        succeeded_course_ids = set()
        failed_course_ids = set()

        for c in active_courses:
            cid = str(c["id"])
            cname = c["coursename"]
            course_ok = True
            course_items = []
            for ctype in (4, 6):
                try:
                    scanned = _scan_course_content(token, cid, cname, ctype, session=session)
                except _KetangpaiAuthError:
                    return None, True
                if scanned is None:
                    course_ok = False
                else:
                    course_items.extend(scanned)
            if course_ok:
                succeeded_course_ids.add(cid)
                items.extend(course_items)
            else:
                failed_course_ids.add(cid)
                # Keep any partial content fetched for this course only if we merge below
                items.extend(course_items)

        if not succeeded_course_ids and failed_course_ids:
            fallback = _fallback_assignments_cache(cache_file, course_id)
            if fallback is not None:
                return fallback, False
            return {"ok": False, "error": "课程任务同步不完整，已保留上次可信数据", "items": [], "sync_complete": False}, False

        # Single-course failure does not blow up the whole batch: preserve cached items for failed courses
        sync_complete = not bool(failed_course_ids)
        if failed_course_ids and old_items:
            for old_item in old_items:
                url = old_item.get("url", "")
                if any(f"courseId={fcid}" in url for fcid in failed_course_ids):
                    items.append(old_item)

        # Deduplicate, merge 30-day unfinished retention, and sort by due_ts
        seen_ids = set()
        unique_items = []
        for it in items:
            if it["id"] not in seen_ids:
                seen_ids.add(it["id"])
                unique_items.append(it)

        local_states = state_to_retention_map(load_state(username))
        items = merge_platform_items_with_retention(
            filter_retention_candidates(old_items, unique_items),
            unique_items,
            local_states,
            now_shanghai(),
        )
        items.sort(key=lambda x: (0 if x.get("due_ts") else 1, x.get("due_ts") or ""))

        # Save cache atomically
        write_json_file(cache_file, {
            "_ts": time_module.time(),
            "items": items,
            "courses": courses,
            "sync_complete": sync_complete,
        })

        filtered = [i for i in items if f"courseId={course_id}" in i.get("url", "")] if course_id else items
        return {
            "ok": True,
            "items": filtered,
            "cached": False,
            "sync_complete": sync_complete,
            "partial": not sync_complete,
            "failed_courses": sorted(failed_course_ids),
        }, False
    finally:
        session.close()


def fetch_assignments(username: str, course_id: str = None, force_fetch: bool = False) -> dict:
    """Fetch assignments & tests from Ketangpai, scanning active courses.

    Results are cached for 30 minutes. Pass course_id to filter.
    """
    token = _get_token(username)
    cache_file = user_dir(username) / "ketangpai_cache.json"

    if not token:
        cached = _fallback_assignments_cache(cache_file, course_id)
        if cached is not None:
            cached.update(disconnected=True, need_setup=True, error="课堂派已断开，正在显示最后一次同步数据")
            return cached
        return {"ok": False, "error": "未登录，请先登录课堂派", "items": [], "need_setup": True}

    # Check memory/file cache
    cached = None
    if not force_fetch and cache_file.exists():
        try:
            raw = read_json_file(cache_file, {})
            ts = raw.get("_ts", 0)
            if time_module.time() - ts < CACHE_TTL:
                cached = raw
                logger.info(f"Using cached Ketangpai assignments ({len(raw.get('items', []))} items)")
        except Exception:
            pass

    if cached is not None:
        items = list(cached.get("items", []))
        if course_id:
            items = [i for i in items if f"courseId={course_id}" in i.get("url", "")]
        return {
            "ok": True,
            "items": items,
            "cached": True,
            "sync_complete": bool(cached.get("sync_complete", True)),
        }

    result, auth_expired = _fetch_assignments_live(username, token, cache_file, course_id)
    if auth_expired:
        logger.info("Ketangpai token expired for %s, attempting silent reauth", username)
        new_token = _try_auto_reauth(username)
        if not new_token:
            return _needs_reauth_response(cache_file, course_id)
        result, auth_expired = _fetch_assignments_live(username, new_token, cache_file, course_id)
        if auth_expired:
            return _needs_reauth_response(cache_file, course_id)

    return result


def _fallback_assignments_cache(cache_file, course_id):
    if not cache_file.exists():
        return None
    try:
        cached = read_json_file(cache_file, {})
        items = list(cached.get("items", []))
        if course_id:
            items = [i for i in items if f"courseId={course_id}" in i.get("url", "")]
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
