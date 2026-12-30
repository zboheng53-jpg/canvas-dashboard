"""Tongji OJ (同济大学竞教融合实训平台 oj.tongji.edu.cn) Client.

Supports:
  1. Tongji Unified Authentication (同济统一身份认证登录 Unified_Certification via iam.tongji.edu.cn)
  2. Local OJ username/password login fallback (U_Login)
  3. Read-only assignment list scraping from:
     - GET /index.php/assignments
     Completion is controlled by the user's local state, not OJ submissions or scores.
     Strictly never opens individual problem pages (/assignments/problems_list/... or /problems/...)
     and never submits any code or form on assignments.
"""

import base64
import html as html_module
from html.parser import HTMLParser
import json
import logging
import re
import time
import threading
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree
from urllib.parse import urlsplit

import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding

import settings
import platform_sync
import http_sync
import auth
import sync_credibility
from platform_state import PlatformStateStore, state_to_retention_map
from platforms.base import merge_platform_items_with_retention
from storage import locked_json_update, read_json_file, write_json_file, load_or_create_bytes, delete_file
from sync_credibility import SyncOutcome, SyncScope
from time_semantics import now_shanghai
from user_paths import DATA_DIR, user_dir

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))

OJ_BASE_URL = "https://oj.tongji.edu.cn"
OJ_LOGIN_URL = f"{OJ_BASE_URL}/index.php/login"
OJ_IAM_LOGIN_URL = f"{OJ_BASE_URL}/index.php/login/Unified_Certification"
OJ_LOCAL_LOGIN_URL = f"{OJ_BASE_URL}/index.php/login/U_Login"
OJ_DASHBOARD_URL = f"{OJ_BASE_URL}/index.php/dashboard"
OJ_ASSIGNMENTS_URL = f"{OJ_BASE_URL}/index.php/assignments"

IAM_BASE_URL = "https://iam.tongji.edu.cn"
IAM_ENTITY_ID = "SYS20240302"
# Public key from https://iam.tongji.edu.cn/idp/themes/default/js/main/crypt.js
IAM_RSA_PUBLIC_KEY_B64 = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC9t16RqQWUE/J1IyOfoNHc4r/h6RPnXcWTJ4I"
    "bhQVUsEqMMm65F0hiytAgozXmVw68yPJywbpblDrx9zl1wdRcdHCoUvmPdr9/oCQtpQyVc7BXZI"
    "N6wJlD6MTeMeni+N0toNPxfXjiAawjNHGZZuT8wQpNEMwsVyJ/lonXaVdGZwIDAQAB"
)

KEY_FILE = DATA_DIR / ".encryption_key"
CACHE_TTL = settings.TONGJIOJ_CACHE_TTL_SECONDS

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

IAM_AJAX_ACCEPT = "application/json, text/javascript, */*; q=0.01"

# In-memory session cookie cache per username
_cookie_cache: dict[str, dict[str, str]] = {}
# Short-lived pending IAM second-factor (加强认证) sessions per username
_pending_iam_sessions: dict[str, dict] = {}
_refresh_lock = threading.RLock()
_refresh_jobs: dict[str, object] = {}
_refresh_context = threading.local()
_fetch_meta_local = threading.local()
_pending_bg_local = threading.local()


class _RefreshCancelled(Exception):
    pass


def _check_refresh_active(username: str):
    job = getattr(_refresh_context, "job", None)
    if job is not None and _refresh_jobs.get(username) is not job:
        raise _RefreshCancelled()


def _connection_revision(username: str) -> int:
    cfg_file = user_dir(username) / "config.json"
    if not cfg_file.exists():
        return 0
    cfg = read_json_file(cfg_file, {})
    return int(cfg.get("tongjioj_connection_revision", 0)) if isinstance(cfg, dict) else 0


def _config_file(username: str):
    with _refresh_lock:
        _check_refresh_active(username)
        return user_dir(username) / "config.json"


def _cache_file(username: str):
    with _refresh_lock:
        _check_refresh_active(username)
        return user_dir(username) / "tongjioj_cache.json"


# ---- Encryption helpers ----

def _get_fernet() -> Fernet:
    return Fernet(load_or_create_bytes(KEY_FILE, Fernet.generate_key))


def _encrypt_rsa_password(plain_password: str, public_key_b64: str | None = None) -> str:
    """Encrypt password with Tongji IAM's RSA public key (PKCS#1 v1.5 + Base64)."""
    der_bytes = base64.b64decode(public_key_b64 or IAM_RSA_PUBLIC_KEY_B64)
    pub_key = serialization.load_der_public_key(der_bytes)
    encrypted = pub_key.encrypt(plain_password.encode("utf-8"), asym_padding.PKCS1v15())
    return base64.b64encode(encrypted).decode("ascii")


# ---- Credential & Cookie storage ----

def save_credentials(
    username: str,
    account: str,
    password: str,
    login_mode: str = "iam",
    cookies: dict[str, str] | None = None,
    *,
    bump_revision: bool | None = None,
):
    """Save encrypted Tongji OJ credentials and optional session cookies."""
    f = _get_fernet()
    cred_payload = json.dumps(
        {"username": account, "password": password, "login_mode": login_mode},
        ensure_ascii=False,
    )
    cred_encrypted = f.encrypt(cred_payload.encode("utf-8")).decode("ascii")

    cookie_encrypted = None
    if cookies:
        cookie_payload = json.dumps(cookies, ensure_ascii=False)
        cookie_encrypted = f.encrypt(cookie_payload.encode("utf-8")).decode("ascii")

    is_explicit = (
        getattr(_refresh_context, "job", None) is None
        and not getattr(_refresh_context, "auto_reauth", False)
        if bump_revision is None
        else bool(bump_revision)
    )

    def _update(cfg):
        cfg["tongjioj_credentials_encrypted"] = cred_encrypted
        if cookie_encrypted is not None:
            cfg["tongjioj_cookies_encrypted"] = cookie_encrypted
        if is_explicit:
            cfg["tongjioj_connection_revision"] = int(cfg.get("tongjioj_connection_revision", 0)) + 1
        return cfg

    with auth.account_write(username), _refresh_lock:
        _check_refresh_active(username)
        if is_explicit:
            # A new explicit login invalidates an older background session.
            _refresh_jobs.pop(username, None)
        if cookies:
            _cookie_cache[username] = dict(cookies)
        locked_json_update(_config_file(username), {}, _update)
        if is_explicit:
            delete_file(_cache_file(username))


def _save_cookies(username: str, cookies: dict[str, str]):
    if not cookies:
        return
    f = _get_fernet()
    cookie_payload = json.dumps(cookies, ensure_ascii=False)
    cookie_encrypted = f.encrypt(cookie_payload.encode("utf-8")).decode("ascii")

    def _update(cfg):
        cfg["tongjioj_cookies_encrypted"] = cookie_encrypted
        return cfg

    with auth.account_write(username), _refresh_lock:
        _check_refresh_active(username)
        _cookie_cache[username] = dict(cookies)
        locked_json_update(_config_file(username), {}, _update)


def load_credentials(username: str) -> dict | None:
    """Load and decrypt stored credentials for `username`."""
    config_file = _config_file(username)
    if not config_file.exists():
        return None
    cfg = read_json_file(config_file, {})
    enc = cfg.get("tongjioj_credentials_encrypted")
    if not enc:
        return None
    try:
        f = _get_fernet()
        raw = f.decrypt(enc.encode("ascii")).decode("utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("username") and data.get("password"):
            return {
                "username": str(data["username"]),
                "password": str(data["password"]),
                "login_mode": str(data.get("login_mode") or "iam"),
            }
    except Exception as e:
        logger.warning(f"Failed to decrypt Tongji OJ credentials for {username}: {e}")
    return None


def _load_cookies(username: str) -> dict[str, str] | None:
    if username in _cookie_cache:
        return dict(_cookie_cache[username])
    config_file = _config_file(username)
    if not config_file.exists():
        return None
    cfg = read_json_file(config_file, {})
    enc = cfg.get("tongjioj_cookies_encrypted")
    if not enc:
        return None
    try:
        f = _get_fernet()
        raw = f.decrypt(enc.encode("ascii")).decode("utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and data:
            with _refresh_lock:
                _check_refresh_active(username)
                _cookie_cache[username] = data
            return dict(data)
    except Exception as e:
        logger.warning(f"Failed to decrypt Tongji OJ cookies for {username}: {e}")
    return None


def has_credentials(username: str) -> bool:
    """Return True if user has stored credentials or session cookies."""
    if username in _cookie_cache:
        return True
    config_file = _config_file(username)
    if not config_file.exists():
        return False
    cfg = read_json_file(config_file, {})
    return bool(cfg.get("tongjioj_credentials_encrypted") or cfg.get("tongjioj_cookies_encrypted"))


def logout(username: str):
    """Clear stored credentials and session cookies and bump connection revision."""
    with auth.account_write(username), _refresh_lock:
        _refresh_jobs.pop(username, None)
        _cookie_cache.pop(username, None)
        _pending_iam_sessions.pop(username, None)
        config_file = user_dir(username) / "config.json"

        def _clear(cfg):
            cfg.pop("tongjioj_credentials_encrypted", None)
            cfg.pop("tongjioj_cookies_encrypted", None)
            cfg.pop("tongjioj_selected_course", None)
            cfg.pop("tongjioj_courses", None)
            cfg["tongjioj_connection_revision"] = int(cfg.get("tongjioj_connection_revision", 0)) + 1
            return cfg

        if config_file.exists() or config_file.parent.exists():
            locked_json_update(config_file, {}, _clear)


def get_selected_course(username: str) -> str | None:
    config_file = _config_file(username)
    if not config_file.exists():
        return None
    cfg = read_json_file(config_file, {})
    return cfg.get("tongjioj_selected_course") or None


def set_selected_course(username: str, course_id: str | None):
    def _update(cfg):
        cfg["tongjioj_selected_course"] = course_id or ""
        return cfg

    locked_json_update(_config_file(username), {}, _update)


def get_saved_courses(username: str) -> list[dict]:
    config_file = _config_file(username)
    if config_file.exists():
        cfg = read_json_file(config_file, {})
        if isinstance(cfg.get("tongjioj_courses"), list):
            return cfg["tongjioj_courses"]
    cache_file = _cache_file(username)
    if cache_file.exists():
        cached = read_json_file(cache_file, {})
        if isinstance(cached, dict) and isinstance(cached.get("courses"), list):
            return cached["courses"]
    return []


def _save_courses(username: str, courses: list[dict]):
    def _update(cfg):
        cfg["tongjioj_courses"] = courses
        return cfg

    with auth.account_write(username), _refresh_lock:
        _check_refresh_active(username)
        locked_json_update(_config_file(username), {}, _update)


# ---- Authentication Flows ----

def _oj_session():
    """Use the dedicated local VPN gateway for all OJ and IAM requests when configured."""
    sess = requests.Session()
    sess.headers.update(DEFAULT_HEADERS)
    if settings.TONGJIOJ_VPN_PROXY_URL:
        proxy = urlsplit(settings.TONGJIOJ_VPN_PROXY_URL)
        if (proxy.scheme != "http" or proxy.hostname not in ("127.0.0.1", "localhost")
                or not proxy.port or proxy.username or proxy.password
                or proxy.path not in ("", "/") or proxy.query or proxy.fragment):
            raise ValueError("Invalid OJ VPN proxy configuration")
        sess.trust_env = False
        sess.proxies.update({"http": settings.TONGJIOJ_VPN_PROXY_URL, "https": settings.TONGJIOJ_VPN_PROXY_URL})
    return sess

def _extract_iam_page_params(html: str, current_url: str) -> tuple[str | None, str | None]:
    """Extract (authnLcKey, spAuthChainCode) from Tongji IAM ActionAuthChain HTML."""
    m_key = re.search(r"authnLcKey=([A-Za-z0-9_-]+)", current_url)
    if not m_key:
        m_key = re.search(r'id=["\']authnLcKey["\'][^>]*value=["\']([^"\']+)["\']', html)
    authn_lc_key = m_key.group(1) if m_key else None

    # spAuthChainCode1 is injected via inline script: $("#spAuthChainCode1").val('4c1eb8...');
    m_chain = re.search(r'\$\(["\']#spAuthChainCode1?["\']\)\.val\(["\']([A-Za-z0-9]+)["\']\)', html)
    if not m_chain:
        m_chain = re.search(r'id=["\']spAuthChainCode(?:1|24)?["\'][^>]*value=["\']([A-Za-z0-9]+)["\']', html)
    sp_chain_code = m_chain.group(1) if m_chain else None
    return authn_lc_key, sp_chain_code


def _parse_iam_ajax_response(resp) -> dict | None:
    """Parse IAM AJAX response as JSON, or fall back to <JSONObject> XML if returned."""
    try:
        data = resp.json()
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    text = (getattr(resp, "text", "") or "").strip()
    if text.startswith("<JSONObject"):
        try:
            root = ElementTree.fromstring(text)
            return {child.tag: (child.text or "") for child in root}
        except Exception:
            pass
    return None


def _clean_iam_error(raw_msg: str | None, fallback: str = "学号或统一身份认证密码错误") -> str:
    if not raw_msg:
        return fallback
    text = html_module.unescape(str(raw_msg))
    text = re.sub(r"<br\s*/?>", "；", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[；;\s]+$", "", text.strip())
    return text or fallback


def _is_oj_authenticated_response(resp) -> bool:
    """Check whether a response from oj.tongji.edu.cn is an authenticated page (not login page)."""
    url = str(getattr(resp, "url", "") or "")
    text = getattr(resp, "text", "") or ""
    if resp.status_code != 200:
        return False
    if urlsplit(url).hostname != "oj.tongji.edu.cn":
        return False
    if "/index.php/login" in url:
        return False
    if 'action="https://oj.tongji.edu.cn/index.php/login/U_Login"' in text:
        return False
    if "Unified_Certification" in text and "统一身份认证登录" in text and "dashboard" not in url:
        return False
    if sync_credibility.looks_like_login_html(text):
        return False
    return True


def _session_cookies_dict(sess: requests.Session) -> dict[str, str]:
    cookies = {}
    for c in sess.cookies:
        if hasattr(c, "name") and hasattr(c, "value"):
            if "oj.tongji.edu.cn" in (getattr(c, "domain", "") or "") or c.name in ("shjsession", "shjcsrftoken", "PHPSESSID"):
                cookies[c.name] = c.value
    if not cookies:
        if hasattr(sess.cookies, "get_dict"):
            cookies = sess.cookies.get_dict()
        elif isinstance(sess.cookies, dict):
            cookies = dict(sess.cookies)
    return cookies


def _restore_oj_cookies(sess: requests.Session, cookies: dict[str, str]):
    # Hostless cookies coexist with rotated server cookies and can send stale
    # duplicate session values. Restore to the same scope used by the OJ server.
    sess.cookies.clear()
    for name, value in cookies.items():
        sess.cookies.set(name, value, domain="oj.tongji.edu.cn", path="/")


def _get_list_page(sess: requests.Session, username: str, url: str):
    for attempt in range(2):
        with _refresh_lock:
            _check_refresh_active(username)
        try:
            response = sess.get(url, timeout=(8, settings.TONGJIOJ_READ_TIMEOUT_SECONDS), allow_redirects=True)
            if response.status_code in (502, 503, 504) and attempt == 0:
                continue
            response.raise_for_status()
            return response
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt or isinstance(exc, requests.exceptions.SSLError):
                raise
    raise RuntimeError("OJ list request did not complete")


def iam_login(username: str, student_id: str, password: str) -> dict:
    """Authenticate to oj.tongji.edu.cn via Tongji Unified Authentication (Unified_Certification)."""
    student_id = (student_id or "").strip()
    if not student_id or not password:
        return {"ok": False, "error": "请输入学号/工号和统一身份认证密码"}

    sess = _oj_session()

    try:
        # Step 1: Visit OJ Unified_Certification endpoint, which redirects to iam.tongji.edu.cn
        r1 = sess.get(OJ_IAM_LOGIN_URL, timeout=15, allow_redirects=True)
        if r1.status_code == 403 and urlsplit(str(r1.url)).hostname == "oj.tongji.edu.cn":
            return {
                "ok": False,
                "error_kind": "auth_expired",
                "code": "oj_forbidden",
                "error": "同济 OJ 拒绝了服务器的访问（HTTP 403），请联系平台管理员检查服务器 IP",
            }
        if r1.status_code >= 500:
            return {
                "ok": False,
                "error_kind": "transient_failure",
                "code": f"http_{r1.status_code}",
                "error": f"统一身份认证服务暂不可用（HTTP {r1.status_code}），请稍后重试",
            }
        if _is_oj_authenticated_response(r1) and "/index.php/dashboard" in str(r1.url):
            cookies = _session_cookies_dict(sess)
            save_credentials(username, student_id, password, login_mode="iam", cookies=cookies)
            return {"ok": True}

        authn_lc_key, sp_chain_code = _extract_iam_page_params(r1.text, str(r1.url))
        if not authn_lc_key or not sp_chain_code:
            logger.warning("Tongji IAM login page missing authnLcKey/spAuthChainCode: url=%s", r1.url)
            return {
                "ok": False,
                "error_kind": "schema_anomaly",
                "code": "iam_page_schema_anomaly",
                "error": "无法解析统一身份认证页面参数，请稍后重试",
            }

        encrypted_pwd = _encrypt_rsa_password(password)

        # Step 2: Check whether verification code is required
        try:
            vc_resp = sess.post(
                f"{IAM_BASE_URL}/idp/displayVerificationCode.do",
                data={
                    "j_username": student_id,
                    "j_authMethodID": "1",
                    "spAuthChainCode": sp_chain_code,
                },
                headers={
                    "Accept": IAM_AJAX_ACCEPT,
                    "Referer": str(r1.url),
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=10,
            )
            if vc_resp.text.strip().lower() == "true":
                return {
                    "ok": False,
                    "error_kind": "auth_expired",
                    "code": "oj_iam_captcha_required",
                    "error": "统一身份认证当前触发图形验证码保护，请稍后重试或使用平台密码登录",
                }
        except Exception:
            pass

        # Step 3: AJAX pre-validation on ActionAuthChain
        action_url = f"{IAM_BASE_URL}/idp/authcenter/ActionAuthChain?authnLcKey={authn_lc_key}"
        form_payload = {
            "j_username": student_id,
            "j_password": encrypted_pwd,
            "j_checkcode": "请输入验证码",
            "op": "login",
            "spAuthChainCode": sp_chain_code,
            "authnLcKey": authn_lc_key,
        }
        r2 = sess.post(
            action_url,
            data=form_payload,
            headers={
                "Accept": IAM_AJAX_ACCEPT,
                "Referer": str(r1.url),
                "Origin": IAM_BASE_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=15,
        )
        if getattr(r2, "status_code", 200) >= 500:
            return {
                "ok": False,
                "error_kind": "transient_failure",
                "code": f"http_{r2.status_code}",
                "error": f"统一身份认证服务暂不可用（HTTP {r2.status_code}），请稍后重试",
            }
        auth_res = _parse_iam_ajax_response(r2)
        if not auth_res:
            return {
                "ok": False,
                "error_kind": "schema_anomaly",
                "code": "iam_invalid_response",
                "error": "统一身份认证返回格式异常，请稍后重试",
            }

        if str(auth_res.get("loginFailed")).lower() != "false":
            view = str(auth_res.get("view") or "")
            auth_list = str(auth_res.get("authList") or "")
            if view in ("biometrics", "4") or auth_list in ("sms", "email"):
                show_username = str(
                    auth_res.get("show_username")
                    or auth_res.get("showViewExcepUsername")
                    or auth_res.get("j_username")
                    or student_id
                )
                mobile = str(auth_res.get("mobile") or "")
                email = str(auth_res.get("email") or "")
                chain_code_24 = str(auth_res.get("currentAuChainCodeEx") or sp_chain_code)
                pending_session = {
                    "session": sess,
                    "student_id": student_id,
                    "password": password,
                    "show_username": show_username,
                    "authn_lc_key": authn_lc_key,
                    "sp_chain_code": chain_code_24,
                    "referer": str(r1.url),
                    "mobile": mobile,
                    "email": email,
                    "created_at": time.time(),
                }
                with auth.account_write(username), _refresh_lock:
                    _check_refresh_active(username)
                    _pending_iam_sessions[username] = pending_session
                auth_methods = []
                if mobile:
                    auth_methods.append({"type": "sms", "label": f"手机短信 ({mobile})"})
                if email:
                    auth_methods.append({"type": "email", "label": f"电子邮箱 ({email})"})
                if not auth_methods:
                    auth_methods.append({"type": "sms", "label": "手机短信验证码"})
                return {
                    "ok": False,
                    "need_second_auth": True,
                    "error_kind": "auth_expired",
                    "code": "oj_iam_reauth_required",
                    "mobile": mobile,
                    "email": email,
                    "auth_methods": auth_methods,
                    "error": "陌生设备首次登录需进行加强认证，请点击「发送验证码」并输入收到的验证码完成登录",
                }
            raw_err = (
                auth_res.get("authnErrorTip")
                or auth_res.get("message")
                or auth_res.get("errorMsg")
            )
            return {
                "ok": False,
                "error_kind": "auth_expired",
                "code": "oj_invalid_credentials",
                "error": _clean_iam_error(raw_err),
            }

        resolved_user = str(auth_res.get("j_username") or student_id)

        # Step 4: Submit AuthnEngine to complete OAuth2 redirect back to OJ
        engine_url = (
            f"{IAM_BASE_URL}/idp/AuthnEngine?"
            f"currentAuth=urn_oasis_names_tc_SAML_2.0_ac_classes_BAMUsernamePassword"
            f"&authnLcKey={authn_lc_key}&entityId={IAM_ENTITY_ID}"
        )
        engine_payload = dict(form_payload, j_username=resolved_user)
        r3 = sess.post(
            engine_url,
            data=engine_payload,
            headers={
                "Referer": str(r1.url),
                "Origin": IAM_BASE_URL,
            },
            timeout=20,
            allow_redirects=True,
        )
        if getattr(r3, "status_code", 200) >= 500:
            return {
                "ok": False,
                "error_kind": "transient_failure",
                "code": f"http_{r3.status_code}",
                "error": f"同济 OJ 服务暂不可用（HTTP {r3.status_code}），请稍后重试",
            }

        if not _is_oj_authenticated_response(r3):
            # Verify by requesting dashboard directly
            r_check = sess.get(OJ_DASHBOARD_URL, timeout=15, allow_redirects=True)
            if getattr(r_check, "status_code", 200) >= 500:
                return {
                    "ok": False,
                    "error_kind": "transient_failure",
                    "code": f"http_{r_check.status_code}",
                    "error": f"同济 OJ 服务暂不可用（HTTP {r_check.status_code}），请稍后重试",
                }
            if not _is_oj_authenticated_response(r_check):
                return {
                    "ok": False,
                    "error_kind": "auth_expired",
                    "code": "oj_session_failed",
                    "error": "统一身份认证成功但未能建立实训平台会话，请确认已注册实训平台账号",
                }

        cookies = _session_cookies_dict(sess)
        save_credentials(username, student_id, password, login_mode="iam", cookies=cookies)
        _pending_iam_sessions.pop(username, None)
        return {"ok": True}
    except requests.Timeout as e:
        logger.warning("Tongji OJ IAM login timeout for %s: %s", username, e)
        return {
            "ok": False,
            "error_kind": "transient_failure",
            "code": "upstream_timeout",
            "error": f"网络连接超时: {e}",
        }
    except requests.RequestException as e:
        logger.warning(f"Tongji OJ IAM login network error for {username}: {e}")
        return {
            "ok": False,
            "error_kind": "transient_failure",
            "code": "upstream_network_error",
            "error": f"网络连接失败: {e}",
        }
    except Exception as e:
        logger.warning(f"Tongji OJ IAM login unexpected error for {username}: {e}")
        return {
            "ok": False,
            "error_kind": "transient_failure",
            "code": "oj_login_error",
            "error": f"登录失败: {e}",
        }


def iam_send_second_auth_code(username: str, auth_type: str = "sms") -> dict:
    """Send SMS or email verification code for pending Tongji IAM enhanced authentication."""
    pending = _pending_iam_sessions.get(username)
    if not pending or (time.time() - pending.get("created_at", 0)) > 600:
        _pending_iam_sessions.pop(username, None)
        return {"ok": False, "error": "加强认证会话已过期，请重新点击「统一身份认证登录」"}

    sess: requests.Session = pending["session"]
    method = "email" if auth_type == "email" else "sms"
    try:
        resp = sess.post(
            f"{IAM_BASE_URL}/idp/sendCheckCode.do",
            data={
                "j_username": pending["show_username"],
                "type": method,
            },
            headers={
                "Accept": IAM_AJAX_ACCEPT,
                "Referer": pending["referer"],
                "Origin": IAM_BASE_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=15,
        )
        data = _parse_iam_ajax_response(resp) or {}
        msg_key = str(data.get("message") or "")
        if "sendSMSCheckCodeSuccessmsg" in msg_key:
            valid_time = str(data.get("validTime") or "3")
            return {"ok": True, "message": f"验证码已发送，有效期 {valid_time} 分钟"}
        if "sendSMSCheckCodeTooFast" in msg_key or "smsVerificationTime" in msg_key:
            return {"ok": False, "error": "获取验证码间隔过短（需间隔3分钟），请稍后再试或直接输入已收到的验证码"}
        return {"ok": False, "error": _clean_iam_error(msg_key or resp.text[:100], "发送验证码失败，请稍后重试")}
    except requests.RequestException as e:
        return {"ok": False, "error": f"发送验证码网络错误: {e}"}


def iam_verify_second_auth_code(username: str, code: str, auth_type: str = "sms") -> dict:
    """Complete Tongji IAM enhanced authentication with the SMS/email verification code."""
    pending = _pending_iam_sessions.get(username)
    if not pending or (time.time() - pending.get("created_at", 0)) > 600:
        _pending_iam_sessions.pop(username, None)
        return {"ok": False, "error": "加强认证会话已过期，请重新点击「统一身份认证登录」"}

    code = (code or "").strip()
    if not re.fullmatch(r"\d{4,8}", code):
        return {"ok": False, "error": "请输入收到的数字验证码"}

    sess: requests.Session = pending["session"]
    authn_lc_key = pending["authn_lc_key"]
    method = "email" if auth_type == "email" else "sms"
    form_4_payload = {
        "j_username": pending["show_username"],
        "type": method,
        "sms_checkcode": code,
        "popViewException": "Pop2",
        "op": "login",
        "spAuthChainCode": pending["sp_chain_code"],
        "j_checkcode": "请输入验证码",
    }
    try:
        action_url = f"{IAM_BASE_URL}/idp/authcenter/ActionAuthChain?authnLcKey={authn_lc_key}"
        r2 = sess.post(
            action_url,
            data=form_4_payload,
            headers={
                "Accept": IAM_AJAX_ACCEPT,
                "Referer": pending["referer"],
                "Origin": IAM_BASE_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=15,
        )
        auth_res = _parse_iam_ajax_response(r2)
        if not auth_res:
            return {"ok": False, "error": "加强认证响应格式异常，请重试"}

        login_failed = str(auth_res.get("loginFailed")).lower()
        view = str(auth_res.get("view") or "")
        if login_failed not in ("false", "none", "") and view != "none":
            raw_err = (
                auth_res.get("authnErrorTip")
                or auth_res.get("message")
                or auth_res.get("errorMsg")
                or "验证码错误或已过期，请重新输入"
            )
            return {"ok": False, "error": _clean_iam_error(raw_err, "验证码错误或已过期，请重新输入")}

        engine_4_url = (
            f"{IAM_BASE_URL}/idp/AuthnEngine?"
            f"currentAuth=urn_oasis_names_tc_SAML_2.0_ac_classes_SMSUsernamePassword"
            f"&authnLcKey={authn_lc_key}&entityId={IAM_ENTITY_ID}"
        )
        r3 = sess.post(
            engine_4_url,
            data=form_4_payload,
            headers={
                "Referer": pending["referer"],
                "Origin": IAM_BASE_URL,
            },
            timeout=20,
            allow_redirects=True,
        )
        if not _is_oj_authenticated_response(r3):
            r_check = sess.get(OJ_DASHBOARD_URL, timeout=15, allow_redirects=True)
            if not _is_oj_authenticated_response(r_check):
                return {"ok": False, "error": "加强认证通过但未能建立实训平台会话，请稍后重试"}

        cookies = _session_cookies_dict(sess)
        save_credentials(
            username,
            pending["student_id"],
            pending["password"],
            login_mode="iam",
            cookies=cookies,
        )
        _pending_iam_sessions.pop(username, None)
        return {"ok": True}
    except requests.RequestException as e:
        return {"ok": False, "error": f"网络连接失败: {e}"}
    except Exception as e:
        return {"ok": False, "error": f"加强认证失败: {e}"}



def local_login(username: str, oj_account: str, password: str) -> dict:
    """Authenticate to oj.tongji.edu.cn via local U_Login form."""
    oj_account = (oj_account or "").strip()
    if not oj_account or not password:
        return {"ok": False, "error": "请输入实训平台用户名和密码"}

    sess = _oj_session()

    try:
        r1 = sess.get(OJ_LOCAL_LOGIN_URL, timeout=15, allow_redirects=True)
        if getattr(r1, "status_code", 200) >= 500:
            return {
                "ok": False,
                "error_kind": "transient_failure",
                "code": f"http_{r1.status_code}",
                "error": f"同济 OJ 登录服务暂不可用（HTTP {r1.status_code}）",
            }
        if getattr(r1, "status_code", 200) == 403:
            return {
                "ok": False,
                "error_kind": "auth_expired",
                "code": "oj_forbidden",
                "error": "同济 OJ 拒绝了登录请求（HTTP 403）",
            }
        m_csrf = re.search(
            r'name=["\']shj_csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
            r1.text,
        )
        csrf_token = m_csrf.group(1) if m_csrf else sess.cookies.get("shjcsrftoken", "")
        r2 = sess.post(
            OJ_LOCAL_LOGIN_URL,
            data={
                "shj_csrf_token": csrf_token,
                "username": oj_account,
                "password": password,
            },
            headers={"Referer": OJ_LOCAL_LOGIN_URL, "Origin": OJ_BASE_URL},
            timeout=15,
            allow_redirects=True,
        )
        if getattr(r2, "status_code", 200) >= 500:
            return {
                "ok": False,
                "error_kind": "transient_failure",
                "code": f"http_{r2.status_code}",
                "error": f"同济 OJ 登录服务暂不可用（HTTP {r2.status_code}）",
            }
        if not _is_oj_authenticated_response(r2):
            return {
                "ok": False,
                "error_kind": "auth_expired",
                "code": "oj_invalid_credentials",
                "error": "实训平台用户名或密码错误",
            }

        cookies = _session_cookies_dict(sess)
        save_credentials(username, oj_account, password, login_mode="local", cookies=cookies)
        return {"ok": True}
    except requests.Timeout as e:
        logger.warning("Tongji OJ local login timeout for %s: %s", username, e)
        return {
            "ok": False,
            "error_kind": "transient_failure",
            "code": "upstream_timeout",
            "error": f"网络连接超时: {e}",
        }
    except requests.RequestException as e:
        logger.warning(f"Tongji OJ local login network error for {username}: {e}")
        return {
            "ok": False,
            "error_kind": "transient_failure",
            "code": "upstream_network_error",
            "error": f"网络连接失败: {e}",
        }
    except Exception as e:
        logger.warning(f"Tongji OJ local login error for {username}: {e}")
        return {
            "ok": False,
            "error_kind": "transient_failure",
            "code": "oj_login_error",
            "error": f"登录失败: {e}",
        }


# ---- HTML Parsing (Read-Only List Pages) ----

class _TableTextParser(HTMLParser):
    """Lightweight HTML table parser that extracts rows of (text, hrefs) per cell.

    Works both with and without an explicit `<tbody>` tag (since raw Sharif-Judge
    PHP HTML omits `<tbody>` after `</thead>`).
    """

    def __init__(self):
        super().__init__()
        self.in_thead = False
        self.in_tr = False
        self.in_td = False
        self.rows: list[list[dict]] = []
        self._current_row: list[dict] = []
        self._current_text: list[str] = []
        self._current_hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        if tag == "thead":
            self.in_thead = True
        elif tag == "tr" and not self.in_thead:
            self.in_tr = True
            self._current_row = []
        elif tag == "td" and self.in_tr:
            self.in_td = True
            self._current_text = []
            self._current_hrefs = []
        elif tag == "a" and self.in_td:
            href = attrs_dict.get("href")
            if href:
                self._current_hrefs.append(href)

    def handle_endtag(self, tag):
        if tag == "thead":
            self.in_thead = False
        elif tag == "tr" and self.in_tr:
            self.in_tr = False
            if self._current_row:
                self.rows.append(self._current_row)
        elif tag == "td" and self.in_td:
            self.in_td = False
            text = re.sub(r"\s+", " ", "".join(self._current_text)).strip()
            self._current_row.append({"text": text, "hrefs": list(self._current_hrefs)})

    def handle_data(self, data):
        if self.in_td:
            self._current_text.append(data)


def _clean_course_name(raw_name: str, course_id: str = "") -> str:
    name = re.sub(r"\s+", " ", (raw_name or "")).strip()
    if course_id:
        name = re.sub(rf"^{re.escape(str(course_id))}\s*:\s*", "", name)
    name = re.sub(r"^\d+\s*:\s*", "", name)
    return name.strip()


def _parse_finish_time(raw_time: str) -> tuple[str, str | None, str | None]:
    """Parse OJ finish time 'YYYY-MM-DD HH:MM:SS' into (due_str, due_date, due_ts)."""
    text = (raw_time or "").strip()
    if not text or text.startswith("0000-00-00"):
        return "无截止时间", None, None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=CST)
            return (
                dt.strftime("%m-%d %H:%M"),
                dt.strftime("%Y-%m-%d %H:%M:%S"),
                dt.isoformat(),
            )
        except ValueError:
            continue
    return text, None, None


def parse_assignments_html(html: str) -> tuple[list[dict], list[dict]]:
    """Parse `/index.php/assignments` HTML into `(courses, assignments)`.

    Does NOT make any network requests or open any assignment/problem links.
    Skips built-in pseudo-courses `0` (`My own assignments`) and `1` (`community`).
    """
    courses, assignments, _, _ = _scan_assignments_html(html)
    return courses, assignments


def _is_valid_finish_time_cell(raw_time: str) -> bool:
    text = (raw_time or "").strip()
    if not text or text.startswith("0000-00-00"):
        return True
    _, _, due_ts = _parse_finish_time(text)
    return due_ts is not None


def _scan_assignments_html_detailed(html: str) -> dict:
    """Scan `/index.php/assignments` HTML with structured scope completeness & anomaly detection."""
    courses: list[dict] = []
    assignments: list[dict] = []
    failed_courses: set[str] = set()
    confirmed_scopes: list[dict] = []
    unconfirmed_scopes: list[dict] = []
    recognized = False

    html_text = html or ""
    anomaly = sync_credibility.classify_http_200_anomaly(html_text, expected_kind="html")
    if anomaly is not None and anomaly.is_login_html:
        return {
            "courses": [],
            "assignments": [],
            "failed_courses": set(),
            "confirmed_scopes": [],
            "unconfirmed_scopes": [],
            "recognized": False,
            "truncated": False,
            "directory_confirmed": False,
            "anomaly_code": anomaly.anomaly_code,
            "anomaly_message": anomaly.message,
            "all_shifted": False,
        }
    truncated = bool(anomaly is not None and anomaly.anomaly_code == "truncated_html_document")

    # Match <h2 id="course_btn" data-id="{cid}" ...><a>{cname}</a>...</h2>
    # followed by <div id="course{cid}" ...>...<table class="sharif_table">...</table>
    heading_pattern = re.compile(
        r'<h2[^>]*\bdata-id=["\'](\d+)["\'][^>]*>.*?<a[^>]*>(.*?)</a>.*?</h2>',
        re.DOTALL | re.IGNORECASE,
    )

    headings = list(heading_pattern.finditer(html_text))
    shifted_course_ids: set[str] = set()
    for index, match in enumerate(headings):
        course_id = match.group(1).strip()
        raw_course_title = re.sub(r"<[^>]+>", "", match.group(2)).strip()
        if course_id in ("0", "1"):
            recognized = True
            continue

        course_name = _clean_course_name(raw_course_title, course_id)
        if not course_name:
            continue
        courses.append({"id": course_id, "name": course_name})

        div_pattern = re.compile(
            rf'<div[^>]*\bid=["\']course{re.escape(course_id)}["\'][^>]*>(.*?)</table>',
            re.DOTALL | re.IGNORECASE,
        )
        section_end = headings[index + 1].start() if index + 1 < len(headings) else len(html_text)
        div_match = div_pattern.search(html_text, match.end(), section_end)
        if not div_match or "<table" not in div_match.group(1).lower():
            failed_courses.add(course_id)
            unconfirmed_scopes.append(
                SyncScope(
                    id=course_id,
                    name=course_name,
                    status="unconfirmed",
                    reason="页面内容被截断" if truncated else "缺少课程作业表格",
                    error_code="truncated_html_document" if truncated else "missing_course_table",
                ).to_dict()
            )
            continue
        recognized = True

        parser = _TableTextParser()
        parser.feed(div_match.group(1) + "</table>")

        course_assignments: list[dict] = []
        course_row_error_reason: str | None = None
        course_row_error_code: str | None = None
        for row in parser.rows:
            if len(row) < 8:
                if row and row[0]["text"] and "nothing to display" not in row[0]["text"].lower():
                    course_row_error_reason = "作业表列数不足或已错位"
                    course_row_error_code = "schema_shifted_table_columns"
                continue
            title = row[0]["text"]
            plan = row[1]["text"]
            prob_cell = row[2]
            submissions_text = row[3]["text"]
            coefficient = row[4]["text"]
            start_time = row[5]["text"]
            finish_time = row[6]["text"]
            status_text = row[7]["text"]

            if not title or "nothing to display" in title.lower():
                continue

            # Extract assignment_id from href (.../assignments/problems_list/3815) without visiting it
            assignment_id = None
            for href in prob_cell["hrefs"]:
                m_aid = re.search(r"/assignments/problems_list/(\d+)", href)
                if m_aid:
                    assignment_id = m_aid.group(1)
                    break

            m_pcount = re.search(r"(\d+)\s*problems?", prob_cell["text"], re.IGNORECASE)
            if not assignment_id or not _is_valid_finish_time_cell(finish_time):
                course_row_error_reason = "作业表列结构错位或缺少题目列表链接/截止时间"
                course_row_error_code = "schema_shifted_table_columns"
                continue

            problem_count = int(m_pcount.group(1)) if m_pcount else 0

            course_assignments.append({
                "assignment_id": str(assignment_id),
                "course_id": str(course_id),
                "course": course_name,
                "title": title,
                "plan": plan,
                "problem_count": problem_count,
                "submissions_text": submissions_text,
                "coefficient": coefficient,
                "start_time": start_time,
                "finish_time": finish_time,
                "status": status_text,
            })

        if course_row_error_code is not None:
            failed_courses.add(course_id)
            shifted_course_ids.add(course_id)
            unconfirmed_scopes.append(
                SyncScope(
                    id=course_id,
                    name=course_name,
                    status="unconfirmed",
                    reason=course_row_error_reason,
                    error_code=course_row_error_code,
                ).to_dict()
            )
        else:
            assignments.extend(course_assignments)
            confirmed_scopes.append(
                SyncScope(id=course_id, name=course_name, status="confirmed").to_dict()
            )

    all_shifted = bool(courses) and len(shifted_course_ids) == len(courses)
    if truncated and recognized and confirmed_scopes and not unconfirmed_scopes:
        unconfirmed_scopes.append(
            SyncScope(
                id="page",
                name="后续课程列表",
                status="unconfirmed",
                reason="页面 HTML 在末尾被截断",
                error_code="truncated_html_document",
            ).to_dict()
        )
        failed_courses.add("page")

    anomaly_code = None
    anomaly_message = None
    directory_confirmed = bool(recognized and not truncated and not all_shifted)
    if not recognized:
        anomaly_code = "truncated_html_document" if truncated else (
            anomaly.anomaly_code if anomaly is not None else "unrecognized_page_structure"
        )
        anomaly_message = (
            "同济OJ页面内容被截断，已保留上次数据"
            if truncated
            else "同济OJ作业列表结构异常，已保留上次数据"
        )
        directory_confirmed = False
    elif all_shifted:
        anomaly_code = "schema_shifted_table_columns"
        anomaly_message = "同济OJ作业表列结构变化或错位，已保留上次数据"
        directory_confirmed = False
    elif truncated and not confirmed_scopes:
        anomaly_code = "truncated_html_document"
        anomaly_message = "同济OJ页面内容被截断，已保留上次数据"
        directory_confirmed = False

    return {
        "courses": courses,
        "assignments": assignments,
        "failed_courses": failed_courses,
        "confirmed_scopes": confirmed_scopes,
        "unconfirmed_scopes": unconfirmed_scopes,
        "recognized": recognized,
        "truncated": truncated,
        "directory_confirmed": directory_confirmed,
        "anomaly_code": anomaly_code,
        "anomaly_message": anomaly_message,
        "all_shifted": all_shifted,
    }


def _scan_assignments_html(html: str):
    detail = _scan_assignments_html_detailed(html)
    return detail["courses"], detail["assignments"], detail["failed_courses"], detail["recognized"]


RETENTION_DAYS = 30


def build_assignment_todos(
    assignments: list[dict],
    selected_course: str | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Project open assignments and Closed assignments within the 30-day retention window.

    Manual completion is overlaid by PlatformStateStore; strictly read-only top-level list.
    """
    now_cst = now.astimezone(CST) if now and now.tzinfo else (now.replace(tzinfo=CST) if now else datetime.now(CST))
    retention_cutoff = now_cst - timedelta(days=RETENTION_DAYS)

    todos: list[dict] = []
    for asg in assignments:
        course_id = str(asg.get("course_id") or "")
        if selected_course and course_id != str(selected_course):
            continue

        assignment_id = str(asg.get("assignment_id") or "")
        course_name = asg.get("course") or ""
        title = asg.get("title") or ""
        status_text = (asg.get("status") or "").strip().lower()

        problem_count = int(asg.get("problem_count") or 0)
        if problem_count <= 0:
            continue

        due_str, due_date, due_ts = _parse_finish_time(asg.get("finish_time") or "")

        # Keep open assignments always; retain Closed assignments for 30 days after finish_time
        if status_text and status_text != "open":
            if not due_ts:
                continue
            try:
                finish_dt = datetime.fromisoformat(due_ts)
                if finish_dt.tzinfo is None:
                    finish_dt = finish_dt.replace(tzinfo=CST)
            except ValueError:
                continue
            if finish_dt < retention_cutoff:
                continue

        todos.append({
            "id": f"tjoj_{assignment_id}",
            "assignment_id": assignment_id,
            "title": title,
            "course": course_name,
            "course_id": course_id,
            "due_str": due_str,
            "due_date": due_date or (asg.get("finish_time") or ""),
            "due_ts": due_ts,
            "start_time": asg.get("start_time") or "",
            "coefficient": asg.get("coefficient") or "",
            "type": "编程作业",
            "type_raw": "assignment",
            "item_type": "assignment",
            "remote_status": "unknown",
            "status": status_text or "open",
            "problem_count": problem_count,
            "url": OJ_ASSIGNMENTS_URL,
        })

    todos.sort(key=lambda t: (0 if t["due_ts"] else 1, t["due_ts"] or "9999-99-99"))
    return todos


# ---- Cache & Live Fetch ----

# Old caches omitted assignments based on submissions. Refresh them without
# deleting the old projection or changing any independently stored local state.
CACHE_SCHEMA_VERSION = 3


def _read_cache_payload(username: str) -> dict | None:
    cache_file = _cache_file(username)
    if not cache_file.exists():
        return None
    cached = read_json_file(cache_file, {})
    if isinstance(cached, dict) and isinstance(cached.get("items"), list):
        return cached
    return None


def _is_cache_fresh(cached: dict | None) -> bool:
    if (
        not cached
        or cached.get("version") != CACHE_SCHEMA_VERSION
        or cached.get("sync_complete") is False
        or not cached.get("updated_at")
    ):
        return False
    try:
        updated_at = datetime.fromisoformat(cached["updated_at"])
        return (datetime.now(CST) - updated_at).total_seconds() < CACHE_TTL
    except Exception:
        return False


def _save_cache_payload(
    username: str,
    items: list[dict],
    courses: list[dict],
    *,
    sync_complete: bool = True,
    previous_updated_at: str | None = None,
):
    with auth.account_write(username), _refresh_lock:
        _check_refresh_active(username)
        payload = {
            "version": CACHE_SCHEMA_VERSION,
            "items": items,
            "courses": courses,
            "sync_complete": bool(sync_complete),
            "updated_at": datetime.now(CST).isoformat() if sync_complete else previous_updated_at,
        }
        write_json_file(_cache_file(username), payload)


def get_cached_assignments(username: str, course_id: str | None = None, *, sync_status: dict | None = None) -> dict:
    """Read the current projection without contacting OJ, even when stale."""
    # Publishing and scheduling both take the account lock first. Reads may
    # recover a pending WAL and must never wait for that lock under _refresh_lock.
    with auth.account_operation(username):
        result = _get_cached_assignments(username, course_id, sync_status=sync_status)
        with _refresh_lock:
            result["refreshing"] = username in _refresh_jobs
        return result


def _get_cached_assignments(username: str, course_id: str | None = None, *, sync_status: dict | None = None) -> dict:
    connected = has_credentials(username)
    if not connected and sync_status is None:
        sync_status = platform_sync.get(username, "tongjioj")
    disconnected = not connected and sync_status["connection_state"] == "disconnected"
    if not connected and not disconnected:
        return {"ok": False, "error": "未配置同济OJ账号", "need_setup": True}
    selected = course_id if course_id is not None else get_selected_course(username)
    payload = _read_cache_payload(username)
    items = payload["items"] if payload is not None else []
    if selected:
        items = [item for item in items if str(item.get("course_id")) == str(selected)]
    return {
        "ok": True, "items": items, "cached": True,
        "disconnected": disconnected, "need_setup": disconnected,
        "has_cache": payload is not None, "stale": not _is_cache_fresh(payload),
        "courses": payload.get("courses", []) if payload is not None else [],
        "selected_course": selected or "",
    }


def _resolve_oj_attempt(attempt_seq: int | None, attempt_started_at: str | None) -> tuple[int, str]:
    if attempt_seq is not None:
        if attempt_started_at is not None:
            return int(attempt_seq), attempt_started_at
        _, fallback_started = platform_sync.begin_sync_attempt()
        return int(attempt_seq), fallback_started
    active = http_sync.current_sync_attempt()
    if active is not None:
        return int(active[0]), active[1]
    return platform_sync.begin_sync_attempt()


def _outcome_from_oj_result(result: dict, cache_exists: bool) -> SyncOutcome:
    raw_state = result.get("sync_state")
    needs_reauth = bool(result.get("needs_reauth") or result.get("code") == "needs_reauth")
    partial = bool(result.get("partial") or result.get("sync_complete") is False)
    is_complete = platform_sync.is_complete_result(result)
    failed = [str(c) for c in (result.get("failed_courses") or []) if c]

    if needs_reauth:
        sync_state = "auth_expired"
    elif raw_state in sync_credibility.SYNC_STATE_SET:
        sync_state = str(raw_state)
    elif sync_credibility._is_schema_error_code(result.get("code")):
        sync_state = "schema_anomaly"
    elif partial and not result.get("cached"):
        sync_state = "partial_success"
    elif is_complete:
        items = result.get("items")
        sync_state = "complete_success" if items else "complete_empty"
    else:
        sync_state = "transient_failure"

    courses = result.get("courses") if isinstance(result.get("courses"), list) else []
    confirmed_scopes = [
        SyncScope(id=str(c.get("id") or ""), name=str(c.get("name") or c.get("id") or ""), status="confirmed").to_dict()
        for c in courses
        if isinstance(c, dict) and str(c.get("id") or "") and str(c.get("id")) not in failed
    ]
    dir_confirmed = sync_state in ("complete_success", "complete_empty", "partial_success")
    return SyncOutcome(
        platform="tongjioj",
        sync_state=sync_state,
        has_cache=bool(result.get("has_cache")) or cache_exists,
        scope_kind="course",
        directory_confirmed=dir_confirmed,
        expected_scope_count=(len(courses) if dir_confirmed else None),
        confirmed_scopes=confirmed_scopes if dir_confirmed else [],
        unconfirmed_scopes=failed,
        item_counts={"total": len(result.get("items") or [])} if dir_confirmed else {},
        error_code="needs_reauth" if needs_reauth else result.get("code"),
        error_message=result.get("error"),
        anomaly_code=result.get("code") if sync_state == "schema_anomaly" else None,
        anomaly_message=result.get("error") if sync_state == "schema_anomaly" else None,
        needs_reauth=needs_reauth,
    )


class _RefreshJob:
    __slots__ = ("initial_identity", "revision", "attempt_seq", "attempt_started_at")

    def __init__(self, initial_identity=None, revision=None, attempt_seq=None, attempt_started_at=None):
        self.initial_identity = initial_identity
        self.revision = revision
        self.attempt_seq = attempt_seq
        self.attempt_started_at = attempt_started_at


def _run_background_refresh(
    username: str,
    job: object,
    initial_identity=None,
    revision: int | None = None,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
):
    _refresh_context.job = job
    try:
        if initial_identity is None:
            initial_identity = getattr(job, "initial_identity", None)
        if revision is None:
            revision = getattr(job, "revision", None)
        if attempt_seq is None:
            attempt_seq = getattr(job, "attempt_seq", None)
        if attempt_started_at is None:
            attempt_started_at = getattr(job, "attempt_started_at", None)
        with auth.account_write(username), _refresh_lock:
            _check_refresh_active(username)
            if initial_identity is None:
                initial_identity = http_sync.get_account_identity(username)
            if revision is None:
                revision = _connection_revision(username)
        seq, started_at = _resolve_oj_attempt(attempt_seq, attempt_started_at)
        u_dir = user_dir(username)

        _pending_bg_local.value = None
        try:
            if fetch_assignments is _ORIG_FETCH_ASSIGNMENTS:
                result = fetch_assignments(username, force_fetch=True, _publish=False)
            else:
                result = fetch_assignments(username, force_fetch=True)
        except _RefreshCancelled:
            return {"ok": False, "committed": False, "reason": "revision_changed"}
        except Exception:
            logger.exception("Tongji OJ background refresh failed")
            result = {
                "ok": False,
                "code": "sync_failed",
                "sync_state": "transient_failure",
                "error": "同济OJ同步失败，请稍后重试",
            }
        pending = getattr(_pending_bg_local, "value", None)
        _pending_bg_local.value = None

        if isinstance(pending, tuple) and len(pending) == 2 and fetch_assignments is _ORIG_FETCH_ASSIGNMENTS:
            outcome, write_cache_fn = pending
        else:
            outcome = _outcome_from_oj_result(result or {}, (u_dir / "tongjioj_cache.json").exists())
            write_cache_fn = None

        auth_ident = auth.session_identity(username)
        expected_identity = initial_identity if (initial_identity is not None and initial_identity == auth_ident) else None

        def _revision_check() -> bool:
            with _refresh_lock:
                if _refresh_jobs.get(username) is not job:
                    return False
            if initial_identity is not None and http_sync.get_account_identity(username) != initial_identity:
                return False
            return has_credentials(username) and _connection_revision(username) == revision

        commit_res = platform_sync.commit_sync_writeback(
            username,
            "tongjioj",
            attempt_seq=seq,
            attempt_started_at=started_at,
            outcome=outcome,
            write_cache_fn=write_cache_fn,
            expected_identity=expected_identity,
            revision_check=_revision_check,
            base_dir=u_dir,
        )
        if not commit_res["committed"]:
            return {"ok": False, "committed": False, "reason": commit_res["reason"]}
        return result
    except _RefreshCancelled:
        return {"ok": False, "committed": False, "reason": "revision_changed"}
    finally:
        with _refresh_lock:
            if _refresh_jobs.get(username) is job:
                _refresh_jobs.pop(username, None)
        del _refresh_context.job


def _finish_refresh(username, job):
    with _refresh_lock:
        if _refresh_jobs.get(username) is job:
            _refresh_jobs.pop(username, None)


def start_background_refresh(username: str, *, retry_reauth=False) -> bool:
    """Deduplicate slow OJ synchronization without occupying a WSGI request thread."""
    with auth.account_operation(username), _refresh_lock:
        if username in _refresh_jobs or not has_credentials(username):
            return False
        identity = http_sync.get_account_identity(username)
        revision = _connection_revision(username)
        attempt_seq, attempt_started_at = platform_sync.begin_sync_attempt()
        job = _RefreshJob(
            initial_identity=identity,
            revision=revision,
            attempt_seq=attempt_seq,
            attempt_started_at=attempt_started_at,
        )
        _refresh_jobs[username] = job
        try:
            scheduled = http_sync.submit_http_sync(
                username,
                "tongjioj",
                lambda: _run_background_refresh(username, job),
                is_connected_fn=has_credentials,
                write_check=lambda: has_credentials(username) and _connection_revision(username) == revision,
                on_finished=lambda: _finish_refresh(username, job),
                retry_reauth=retry_reauth,
                attempt_seq=attempt_seq,
                attempt_started_at=attempt_started_at,
            )
            if not scheduled:
                _refresh_jobs.pop(username, None)
                return False
        except Exception:
            _refresh_jobs.pop(username, None)
            raise
        return True


def _classify_oj_login_failure(login_res: dict) -> tuple[str, dict]:
    if login_res.get("need_second_auth"):
        return (
            "同济OJ需要完成加强认证，请重新连接",
            {"error_kind": "auth_expired", "code": "oj_iam_reauth_required"},
        )
    kind = login_res.get("error_kind")
    code = login_res.get("code")
    err = str(login_res.get("error") or "")
    if kind in ("auth_expired", "transient_failure", "schema_anomaly"):
        default_err = (
            "同济OJ网络请求失败，请稍后重试"
            if kind == "transient_failure"
            else ("统一身份认证页面结构异常，已保留上次数据" if kind == "schema_anomaly" else "自动重新登录失败，请重新配置账号")
        )
        return err or default_err, {"error_kind": kind, "code": code or ("needs_reauth" if kind == "auth_expired" else "sync_failed")}
    if err.startswith("网络") or "超时" in err:
        return "同济OJ网络请求失败，请稍后重试", {"error_kind": "transient_failure", "code": "upstream_network_error"}
    return err or "自动重新登录失败，请重新配置账号", {"error_kind": "auth_expired", "code": "needs_reauth"}


def _fetch_authenticated_assignments_detailed(username: str) -> tuple[str | None, str | None, dict]:
    """Return `(assignments_html, error_message, meta)` using stored session or re-login."""
    sess = _oj_session()

    cookies = _load_cookies(username)
    if cookies:
        _restore_oj_cookies(sess, cookies)

    def _try_get_assignments():
        r_asg = _get_list_page(sess, username, OJ_ASSIGNMENTS_URL)
        if not _is_oj_authenticated_response(r_asg):
            return None
        return r_asg.text

    try:
        asg_html = _try_get_assignments()
        if asg_html is not None:
            _save_cookies(username, _session_cookies_dict(sess))
            return asg_html, None, {"error_kind": None, "code": None}
    except requests.HTTPError as e:
        status_code = getattr(getattr(e, "response", None), "status_code", None)
        if status_code not in (401, 403):
            logger.warning("Tongji OJ list HTTP error: status=%s", status_code)
            return (
                None,
                f"同济OJ服务暂不可用（HTTP {status_code}），请稍后重试" if status_code else "同济OJ网络请求失败，请稍后重试",
                {"error_kind": "transient_failure", "code": f"http_{status_code}" if status_code else "upstream_network_error"},
            )
    except requests.Timeout:
        logger.warning("Tongji OJ list fetch failed: Timeout")
        return None, "同济OJ响应超时，请稍后重试", {"error_kind": "transient_failure", "code": "upstream_timeout"}
    except requests.RequestException as e:
        logger.warning("Tongji OJ list fetch failed: %s", type(e).__name__)
        return None, "同济OJ网络请求失败，请稍后重试", {"error_kind": "transient_failure", "code": "upstream_network_error"}

    # Session expired or missing -> try automatic re-login with stored credentials
    creds = load_credentials(username)
    if not creds:
        with _refresh_lock:
            _check_refresh_active(username)
            _cookie_cache.pop(username, None)
        return (
            None,
            "会话已过期，请重新登录同济竞教实训平台",
            {"error_kind": "auth_expired", "code": "oj_session_expired"},
        )

    login_mode = creds.get("login_mode") or "iam"
    prev_auto = getattr(_refresh_context, "auto_reauth", False)
    _refresh_context.auto_reauth = True
    try:
        if login_mode == "local":
            login_res = local_login(username, creds["username"], creds["password"])
        else:
            login_res = iam_login(username, creds["username"], creds["password"])
    finally:
        _refresh_context.auto_reauth = prev_auto

    if not login_res.get("ok"):
        err_msg, meta = _classify_oj_login_failure(login_res)
        return None, err_msg, meta

    # Retry page fetch with fresh cookies
    fresh_cookies = _load_cookies(username) or {}
    _restore_oj_cookies(sess, fresh_cookies)
    try:
        asg_html = _try_get_assignments()
        if asg_html is not None:
            _save_cookies(username, _session_cookies_dict(sess))
            return asg_html, None, {"error_kind": None, "code": None}
        return (
            None,
            "登录后仍无法读取作业页面，请重新连接",
            {"error_kind": "auth_expired", "code": "needs_reauth"},
        )
    except requests.HTTPError as e:
        status_code = getattr(getattr(e, "response", None), "status_code", None)
        if status_code in (401, 403):
            return (
                None,
                f"同济OJ拒绝访问（HTTP {status_code}），请重新连接",
                {"error_kind": "auth_expired", "code": "needs_reauth"},
            )
        return (
            None,
            "同济OJ网络请求失败，请稍后重试",
            {"error_kind": "transient_failure", "code": f"http_{status_code}" if status_code else "upstream_network_error"},
        )
    except requests.Timeout:
        return None, "同济OJ响应超时，请稍后重试", {"error_kind": "transient_failure", "code": "upstream_timeout"}
    except requests.RequestException:
        return None, "同济OJ网络请求失败，请稍后重试", {"error_kind": "transient_failure", "code": "upstream_network_error"}


def _fetch_authenticated_assignments(username: str) -> tuple[str | None, str | None]:
    """Return `(assignments_html, error_message)` using stored session or re-login."""
    asg_html, err, meta = _fetch_authenticated_assignments_detailed(username)
    _fetch_meta_local.value = meta
    return asg_html, err


_ORIG_FETCH_AUTHENTICATED_ASSIGNMENTS = _fetch_authenticated_assignments


def fetch_courses(username: str) -> dict:
    """Return enrolled courses for `username`."""
    saved = get_saved_courses(username)
    if saved:
        return {"ok": True, "courses": saved}

    if not has_credentials(username):
        return {"ok": False, "error": "未配置同济OJ账号", "need_setup": True}

    asg_html, err = _fetch_authenticated_assignments(username)
    if err or asg_html is None:
        return {"ok": False, "error": err or "获取课程失败"}

    detail = _scan_assignments_html_detailed(asg_html)
    if detail["failed_courses"] or not detail["recognized"] or detail["anomaly_code"] or detail["truncated"]:
        return {"ok": False, "error": detail["anomaly_message"] or "同济OJ课程列表结构不完整"}
    _save_courses(username, detail["courses"])
    return {"ok": True, "courses": detail["courses"]}


def fetch_assignments(
    username: str,
    course_id: str | None = None,
    force_fetch: bool = False,
    *,
    attempt_seq: int | None = None,
    attempt_started_at: str | None = None,
    _publish: bool = True,
) -> dict:
    """Fetch assignments without inferring completion from OJ submissions or scores."""
    if not _publish:
        _pending_bg_local.value = None

    if not has_credentials(username):
        return {"ok": False, "error": "未配置同济OJ账号", "need_setup": True}

    selected = course_id if course_id is not None else get_selected_course(username)
    cached_payload = _read_cache_payload(username)

    if not force_fetch and _is_cache_fresh(cached_payload):
        return get_cached_assignments(username, course_id)

    u_dir = user_dir(username)
    initial_identity = http_sync.get_account_identity(username)
    initial_revision = _connection_revision(username)
    seq, started_at = _resolve_oj_attempt(attempt_seq, attempt_started_at)
    auth_ident = auth.session_identity(username)
    expected_identity = initial_identity if (initial_identity is not None and initial_identity == auth_ident) else None

    def _revision_check() -> bool:
        if initial_identity is not None and http_sync.get_account_identity(username) != initial_identity:
            return False
        return has_credentials(username) and _connection_revision(username) == initial_revision

    def _finalize(outcome: SyncOutcome, write_cache_fn=None) -> dict | None:
        if _publish:
            return platform_sync.commit_sync_writeback(
                username,
                "tongjioj",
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

    _fetch_meta_local.value = None
    asg_html, err = _fetch_authenticated_assignments(username)
    fetch_meta = (
        getattr(_fetch_meta_local, "value", None)
        if _fetch_authenticated_assignments is _ORIG_FETCH_AUTHENTICATED_ASSIGNMENTS
        else None
    )
    _fetch_meta_local.value = None

    has_cache = cached_payload is not None
    if err or asg_html is None:
        error_kind = (fetch_meta or {}).get("error_kind")
        code = (fetch_meta or {}).get("code")
        if error_kind not in ("auth_expired", "transient_failure", "schema_anomaly"):
            if err and "超时" in err:
                error_kind = "transient_failure"
                code = "upstream_timeout"
            elif err and any(
                message in err
                for message in ("会话已过期", "加强认证", "重新配置账号", "密码错误", "登录后仍无法", "重新连接", "403")
            ):
                error_kind = "auth_expired"
                code = "needs_reauth"
            else:
                error_kind = "transient_failure"
                code = "sync_failed"

        public_code = "needs_reauth" if error_kind == "auth_expired" else (code or "sync_failed")
        err_msg = err or "获取同济OJ作业失败"
        outcome = SyncOutcome(
            platform="tongjioj",
            sync_state=error_kind,
            has_cache=has_cache,
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            error_code=public_code,
            error_message=err_msg,
            anomaly_code=public_code if error_kind == "schema_anomaly" else None,
            anomaly_message=err_msg if error_kind == "schema_anomaly" else None,
            needs_reauth=(error_kind == "auth_expired"),
        )
        _finalize(outcome)
        if cached_payload is not None:
            items = cached_payload["items"]
            if selected:
                items = [it for it in items if str(it.get("course_id")) == str(selected)]
            return {
                "ok": True,
                "items": items,
                "cached": True,
                "stale": True,
                "has_cache": True,
                "code": public_code,
                "sync_state": error_kind,
                "error": err_msg,
                **({"needs_reauth": True} if error_kind == "auth_expired" else {}),
            }
        return {
            "ok": False,
            "code": public_code,
            "sync_state": error_kind,
            "error": err_msg,
            **({"needs_reauth": True} if error_kind == "auth_expired" else {}),
        }

    scan = _scan_assignments_html_detailed(asg_html)
    courses = scan["courses"]
    all_assignments = scan["assignments"]
    failed_courses = scan["failed_courses"]
    confirmed_scopes = scan["confirmed_scopes"]
    unconfirmed_scopes = scan["unconfirmed_scopes"]
    anomaly_code = scan["anomaly_code"]
    anomaly_message = scan["anomaly_message"]

    # Hard schema anomaly (login HTML, unrecognized HTML, all courses shifted, truncated with 0 confirmed,
    # or courses exist with 0 confirmed and missing tables): strictly protect cache!
    if anomaly_code or (courses and not confirmed_scopes and failed_courses):
        resolved_code = anomaly_code or "missing_course_table"
        resolved_msg = anomaly_message or "同济OJ作业列表结构异常，已保留上次数据"
        outcome = SyncOutcome(
            platform="tongjioj",
            sync_state="schema_anomaly",
            has_cache=has_cache,
            scope_kind="course",
            directory_confirmed=False,
            expected_scope_count=None,
            unconfirmed_scopes=unconfirmed_scopes,
            error_code=resolved_code,
            error_message=resolved_msg,
            anomaly_code=resolved_code,
            anomaly_message=resolved_msg,
        )
        _finalize(outcome)
        if cached_payload is not None:
            items = cached_payload["items"]
            if selected:
                items = [it for it in items if str(it.get("course_id")) == str(selected)]
            return {
                "ok": True,
                "items": items,
                "cached": True,
                "stale": True,
                "has_cache": True,
                "code": resolved_code,
                "sync_state": "schema_anomaly",
                "schema_anomaly": True,
                "error": resolved_msg,
            }
        return {
            "ok": False,
            "code": resolved_code,
            "sync_state": "schema_anomaly",
            "schema_anomaly": True,
            "error": resolved_msg,
        }

    all_fresh_todos = build_assignment_todos(all_assignments)
    is_partial = bool(failed_courses or unconfirmed_scopes or scan["truncated"])
    verified_ids = {s["id"] for s in confirmed_scopes}
    preserve_fn = (lambda item: str(item.get("course_id")) not in verified_ids) if is_partial else None

    if is_partial:
        sync_state = "partial_success"
        dir_confirmed = bool(scan["directory_confirmed"])
        expected_count = len(courses) if dir_confirmed else None
        partial_names = [s["name"] or s["id"] for s in unconfirmed_scopes] or sorted(failed_courses)
        err_msg = (
            f"同济OJ部分课程作业列表不完整（{'、'.join(partial_names[:5])}），已保留上次数据"
            if partial_names
            else "同济OJ部分课程作业列表不完整，已保留上次数据"
        )
        outcome = SyncOutcome(
            platform="tongjioj",
            sync_state="partial_success",
            has_cache=True,
            scope_kind="course",
            directory_confirmed=dir_confirmed,
            expected_scope_count=expected_count,
            confirmed_scopes=confirmed_scopes,
            unconfirmed_scopes=unconfirmed_scopes,
            error_code="sync_incomplete",
            error_message=err_msg,
            anomaly_code="truncated_html_document" if scan["truncated"] else None,
            anomaly_message="同济OJ页面内容被截断，已保留未确认课程数据" if scan["truncated"] else None,
        )
    else:
        sync_state = "complete_success" if all_fresh_todos else "complete_empty"
        outcome = SyncOutcome(
            platform="tongjioj",
            sync_state=sync_state,
            has_cache=True,
            scope_kind="course",
            directory_confirmed=True,
            expected_scope_count=len(courses),
            confirmed_scopes=confirmed_scopes,
        )

    merged_holder: dict = {}

    def _merge_and_prepare():
        cur_payload = _read_cache_payload(username)
        old_items = cur_payload.get("items", []) if isinstance(cur_payload, dict) else []
        local_states = state_to_retention_map(load_state(username))
        merged, report = merge_platform_items_with_retention(
            old_items,
            all_fresh_todos,
            local_states,
            now_shanghai(),
            preserve_unseen=preserve_fn,
            return_report=True,
        )
        merged.sort(key=lambda t: (0 if t.get("due_ts") else 1, t.get("due_ts") or "9999-99-99"))
        merged_courses = list(courses)
        if is_partial and cur_payload:
            known_courses = {str(c["id"]): c for c in cur_payload.get("courses", []) if isinstance(c, dict) and c.get("id")}
            known_courses.update((str(c["id"]), c) for c in courses)
            merged_courses = list(known_courses.values())
        prev_updated_at = cur_payload.get("updated_at") if isinstance(cur_payload, dict) else None
        return merged, merged_courses, report, prev_updated_at

    def _write_oj_cache():
        merged, merged_courses, report, prev_updated_at = _merge_and_prepare()
        _save_cache_payload(
            username,
            merged,
            merged_courses,
            sync_complete=not is_partial,
            previous_updated_at=prev_updated_at,
        )
        outcome.item_counts = report.to_dict()
        merged_holder["items"] = merged
        merged_holder["courses"] = merged_courses
        return merged

    if _publish:
        commit_res = _finalize(outcome, write_cache_fn=_write_oj_cache)
        if not commit_res["committed"]:
            return {
                "ok": False,
                "committed": False,
                "reason": commit_res["reason"],
                "items": [],
                "cached": True,
            }
        final_items = merged_holder["items"]
        final_courses = merged_holder["courses"]
    else:
        final_items, final_courses, preview_report, _ = _merge_and_prepare()
        outcome.item_counts = preview_report.to_dict()
        _finalize(outcome, write_cache_fn=_write_oj_cache)

    filtered_todos = (
        [it for it in final_items if str(it.get("course_id")) == str(selected)]
        if selected
        else final_items
    )
    result = {
        "ok": True,
        "items": filtered_todos,
        "courses": final_courses,
        "cached": False,
        "has_cache": True,
        "selected_course": selected or "",
        "sync_state": sync_state,
    }
    if is_partial:
        result.update(
            sync_complete=False,
            partial=True,
            code="sync_incomplete",
            error=outcome.error_message,
            failed_courses=sorted(failed_courses),
        )
    return result


_ORIG_FETCH_ASSIGNMENTS = fetch_assignments


# ---- Local State Management (hidden / highlighted / deleted / completed / overrides) ----

has_token = has_credentials

_STATE = PlatformStateStore(lambda username: user_dir(username) / "tongjioj_state.json", str, cache_filename="tongjioj_cache.json")
load_state = _STATE.load
save_state = _STATE.save
update_state = _STATE.update
update_override = _STATE.update_override
delete_expired_hidden = _STATE.delete_expired_hidden
