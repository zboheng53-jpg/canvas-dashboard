"""Bridge implementations of ``PlatformAdapter`` for all 6 supported platforms.

Supported platforms:
- ``canvas``: Canvas iCal calendar feed (read-only, no auto-renew).
- ``haoke``: Tongji Haoke platform (token + encrypted password auto-renew).
- ``zhixuemeng``: Zhixuemeng platform (JWT token + optional saved password auto-renew).
- ``zhihuishu``: Zhihuishu API fast path (cookies + course_meta) with optional browser fallback.
- ``ketangpai``: Ketangpai platform (token + optional saved password auto-renew).
- ``tongjioj``: Tongji OJ read-only assignment list scraper (never opens problem pages or submits).
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import json
import logging
import re
import time as time_module
from typing import Any
from urllib.parse import urlsplit

import requests

import canvas_auth
from credential_vault import (
    AuthExpiredError,
    CredentialRecord,
    IncompleteSyncError,
    ReauthRequiredError,
    UpstreamTransientError,
)
import db
import haoke_client
import ketangpai_client
from platforms.base import (
    DEFAULT_RETENTION_DAYS,
    NormalizedPlatformItem,
    PlatformAdapter,
    PlatformCapabilities,
)
import tongji_oj_client
import zhihuishu_browser
import zhixuemeng_client

logger = logging.getLogger(__name__)

CANONICAL_PLATFORMS: tuple[str, ...] = (
    "canvas",
    "haoke",
    "zhixuemeng",
    "zhihuishu",
    "ketangpai",
    "tongjioj",
)


def _as_dict(payload: Any) -> dict[str, Any]:
    return payload if isinstance(payload, dict) else {}


def _extract_jwt_username(token: str) -> str | None:
    try:
        parts = str(token).split(".")
        if len(parts) < 2:
            return None
        payload_b64 = parts[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        username = payload.get("username")
        return str(username) if username else None
    except Exception:
        return None


def _normalize_items(
    raw_items: list[dict[str, Any]],
    *,
    platform: str,
) -> list[NormalizedPlatformItem]:
    normalized: list[NormalizedPlatformItem] = []
    seen: set[str] = set()
    for raw in raw_items or []:
        if not isinstance(raw, dict) or raw.get("id") is None:
            continue
        item = NormalizedPlatformItem.from_dict(raw, platform=platform)
        if item.id in seen:
            continue
        seen.add(item.id)
        normalized.append(item)
    return normalized


class CanvasAdapter:
    """PlatformAdapter for Canvas iCal feeds."""

    platform = "canvas"
    capabilities = PlatformCapabilities(
        supports_auto_renew=False,
        supports_async_http=True,
        requires_browser_fallback=False,
        readonly=True,
        max_course_concurrency=1,
        supports_item_types=("assignment",),
        retention_days=DEFAULT_RETENTION_DAYS,
    )

    @staticmethod
    def _extract_feed_url(credential: CredentialRecord) -> str | None:
        for payload in (_as_dict(credential.secret_payload), _as_dict(credential.session_payload)):
            for key in ("calendar_feed_url", "feed_url", "url", "value"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return None

    async def fetch_items(
        self,
        credential: CredentialRecord,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        feed_url = self._extract_feed_url(credential)
        if not feed_url:
            raise ReauthRequiredError("未配置 Canvas 日历馈送源 URL", code="missing_feed_url")

        valid, error = await asyncio.to_thread(canvas_auth.validate_feed_url, feed_url)
        if not valid:
            raise ReauthRequiredError(error or "Canvas 日历链接无效", code="invalid_feed_url")

        status_code: int
        body_text: str

        used_async_client = False
        if http_client is not None:
            try:
                resp = await http_client.get(feed_url, follow_redirects=False)
                status_code = int(getattr(resp, "status_code", 200))
                body_text = str(getattr(resp, "text", ""))
                used_async_client = True
            except TypeError:
                # FallbackAsyncHttpClient or minimal mock transport without follow_redirects
                try:
                    resp = await http_client.get(feed_url)
                    status_code = int(getattr(resp, "status_code", 200))
                    body_text = str(getattr(resp, "text", ""))
                    used_async_client = True
                except RuntimeError:
                    used_async_client = False
            except RuntimeError:
                # FallbackAsyncHttpClient with no custom transport falls back to requests in thread
                used_async_client = False
            except Exception as exc:
                raise UpstreamTransientError(
                    f"Canvas 日历拉取失败: {type(exc).__name__}",
                    code="canvas_request_error",
                ) from exc

        if not used_async_client:
            try:
                resp = await asyncio.to_thread(
                    requests.get,
                    feed_url,
                    timeout=30,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise UpstreamTransientError(
                    f"Canvas 日历请求失败: {type(exc).__name__}",
                    code="canvas_request_error",
                ) from exc
            status_code = int(getattr(resp, "status_code", 200))
            body_text = str(getattr(resp, "text", ""))

        if status_code in (401, 403):
            raise ReauthRequiredError("Canvas 日历链接认证失效，请重新配置", code=f"http_{status_code}")
        if status_code != 200:
            raise UpstreamTransientError(f"Canvas 日历源返回 HTTP {status_code}", code=f"http_{status_code}")

        try:
            raw_items = await asyncio.to_thread(canvas_auth._parse_ical, body_text)
        except Exception as exc:
            raise UpstreamTransientError(
                f"Canvas iCal 解析失败: {type(exc).__name__}",
                code="canvas_parse_error",
            ) from exc

        return _normalize_items(raw_items, platform=self.platform)

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        raise ReauthRequiredError("Canvas 日历馈送源不支持自动续期", code="renew_unsupported")


class HaokeAdapter:
    """PlatformAdapter for Tongji Haoke platform."""

    platform = "haoke"
    capabilities = PlatformCapabilities(
        supports_auto_renew=True,
        supports_async_http=True,
        requires_browser_fallback=False,
        readonly=True,
        max_course_concurrency=4,
        supports_item_types=("assignment", "exam", "quiz", "checkin", "material", "notice", "other"),
        retention_days=DEFAULT_RETENTION_DAYS,
    )

    @staticmethod
    def _extract_token(credential: CredentialRecord) -> str | None:
        session = _as_dict(credential.session_payload)
        for key in ("token", "haoke_token", "value"):
            val = session.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    @staticmethod
    def _extract_login_secret(secret_payload: dict[str, Any]) -> tuple[str | None, str | None]:
        secret = _as_dict(secret_payload)
        haoke_user = secret.get("username") or secret.get("haoke_username")
        password = secret.get("password")
        if not password and secret.get("password_encrypted"):
            try:
                password = haoke_client._decrypt_password_local(str(secret["password_encrypted"]))
            except Exception:
                password = None
        if haoke_user and password:
            return str(haoke_user), str(password)
        return None, None

    async def fetch_items(
        self,
        credential: CredentialRecord,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        token = self._extract_token(credential)
        if not token:
            raise AuthExpiredError("好课会话令牌缺失，需要续期或重新登录", code="missing_token")

        try:
            raw_items = await asyncio.to_thread(haoke_client._fetch_all_todos, token)
        except haoke_client.HaokeAuthError as exc:
            raise AuthExpiredError(str(exc), code="haoke_auth_expired") from exc
        except haoke_client.HaokeApiError as exc:
            raise UpstreamTransientError(str(exc), code="haoke_api_error") from exc
        except Exception as exc:
            raise UpstreamTransientError(
                f"好课同步异常: {type(exc).__name__}",
                code="haoke_fetch_error",
            ) from exc

        return _normalize_items(raw_items, platform=self.platform)

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        haoke_user, password = self._extract_login_secret(secret_payload)
        if not haoke_user or not password:
            raise ReauthRequiredError("缺少好课账号密码，无法自动续期", code="missing_secret")

        token = await asyncio.to_thread(haoke_client._login, haoke_user, password)
        if not token:
            raise ReauthRequiredError("好课自动重登失败，请重新配置账号密码", code="haoke_login_failed")
        return {"token": token}


class ZhixuemengAdapter:
    """PlatformAdapter for Zhixuemeng (智学盟)."""

    platform = "zhixuemeng"
    capabilities = PlatformCapabilities(
        supports_auto_renew=True,
        supports_async_http=True,
        requires_browser_fallback=False,
        readonly=True,
        max_course_concurrency=4,
        supports_item_types=("assignment", "exam", "quiz", "checkin", "material", "notice", "other"),
        retention_days=DEFAULT_RETENTION_DAYS,
    )

    @staticmethod
    def _extract_token(credential: CredentialRecord) -> str | None:
        session = _as_dict(credential.session_payload)
        for key in ("token", "zhixuemeng_token", "value"):
            val = session.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        enc = session.get("zhixuemeng_token_encrypted")
        if isinstance(enc, str) and enc.strip():
            try:
                return zhixuemeng_client._decrypt_token(enc)
            except Exception:
                return None
        return None

    @staticmethod
    def _extract_login_secret(secret_payload: dict[str, Any]) -> tuple[str | None, str | None]:
        secret = _as_dict(secret_payload)
        zxm_user = secret.get("username") or secret.get("zxm_username")
        password = secret.get("password")
        if (not zxm_user or not password) and secret.get("zhixuemeng_credentials_encrypted"):
            try:
                decoded = json.loads(zhixuemeng_client._decrypt_token(str(secret["zhixuemeng_credentials_encrypted"])))
                zxm_user = zxm_user or decoded.get("username")
                password = password or decoded.get("password")
            except Exception:
                pass
        if zxm_user and password:
            return str(zxm_user), str(password)
        return None, None

    async def fetch_items(
        self,
        credential: CredentialRecord,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        token = self._extract_token(credential)
        if not token:
            raise AuthExpiredError("智学盟令牌缺失", code="missing_token")

        zxm_username = _extract_jwt_username(token)
        if not zxm_username:
            raise AuthExpiredError("智学盟令牌无法解析用户身份", code="invalid_token")

        def _fetch_courses_sync() -> list[str]:
            resp = requests.get(
                f"{zhixuemeng_client.BASE_URL}/edu/eduCourseUser/list",
                params={"pageSize": "10000", "username": zxm_username},
                headers={"X-Access-Token": token},
                timeout=15,
            )
            status = getattr(resp, "status_code", 200)
            if status in (401, 403):
                raise AuthExpiredError(f"智学盟课程接口返回 HTTP {status}", code=f"http_{status}")
            data = resp.json()
            if not data.get("success"):
                if zhixuemeng_client._is_auth_expired_response(data, http_status=status):
                    raise AuthExpiredError(data.get("message", "智学盟登录态已失效"), code="zxm_auth_expired")
                raise UpstreamTransientError(data.get("message", "获取智学盟课程列表失败"), code="zxm_course_error")
            records = (data.get("result") or {}).get("records") or []
            return zhixuemeng_client._select_active_course_codes(records)

        try:
            course_codes = await asyncio.to_thread(_fetch_courses_sync)
        except (AuthExpiredError, ReauthRequiredError, UpstreamTransientError):
            raise
        except Exception as exc:
            raise UpstreamTransientError(
                f"智学盟课程获取失败: {type(exc).__name__}",
                code="zxm_request_error",
            ) from exc

        sem = course_semaphore or asyncio.Semaphore(self.capabilities.max_course_concurrency)

        async def _scan_one(cc: str) -> tuple[str, list[dict[str, Any]] | None]:
            async with sem:
                def _run_scan() -> list[dict[str, Any]] | None:
                    sess = requests.Session()
                    try:
                        try:
                            return zhixuemeng_client._scan_course(token, cc, session=sess)
                        except TypeError:
                            return zhixuemeng_client._scan_course(token, cc)
                    finally:
                        sess.close()

                try:
                    res = await asyncio.to_thread(_run_scan)
                    return cc, res
                except zhixuemeng_client._ZxmAuthError as exc:
                    raise AuthExpiredError(str(exc), code="zxm_auth_expired") from exc

        scan_results = await asyncio.gather(*(_scan_one(cc) for cc in course_codes))
        raw_items: list[dict[str, Any]] = []
        failed_courses: list[str] = []
        for cc, course_items in scan_results:
            if course_items is None:
                failed_courses.append(cc)
            else:
                raw_items.extend(course_items)

        if failed_courses:
            raise IncompleteSyncError(
                f"智学盟部分课程同步失败 ({len(failed_courses)} 门)",
                code="zxm_incomplete_sync",
                failed_courses=failed_courses,
            )

        return _normalize_items(raw_items, platform=self.platform)

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        zxm_user, password = self._extract_login_secret(secret_payload)
        if not zxm_user or not password:
            raise ReauthRequiredError("未保存智学盟密码，无法自动续期", code="missing_secret")

        def _do_login() -> dict[str, Any]:
            resp = requests.post(
                f"{zhixuemeng_client.BASE_URL}/sys/mLogin",
                json={"username": zxm_user, "password": password},
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            return resp.json()

        try:
            data = await asyncio.to_thread(_do_login)
        except Exception as exc:
            raise UpstreamTransientError(
                f"智学盟续期网络异常: {type(exc).__name__}",
                code="zxm_renew_network_error",
            ) from exc

        if data.get("success") and isinstance(data.get("result"), dict) and data["result"].get("token"):
            return {"token": str(data["result"]["token"])}
        raise ReauthRequiredError(str(data.get("message") or "智学盟自动续期失败"), code="zxm_renew_failed")


class KetangpaiAdapter:
    """PlatformAdapter for Ketangpai (课堂派)."""

    platform = "ketangpai"
    capabilities = PlatformCapabilities(
        supports_auto_renew=True,
        supports_async_http=True,
        requires_browser_fallback=False,
        readonly=True,
        max_course_concurrency=4,
        supports_item_types=("assignment", "quiz"),
        retention_days=DEFAULT_RETENTION_DAYS,
    )

    @staticmethod
    def _extract_token(credential: CredentialRecord) -> str | None:
        session = _as_dict(credential.session_payload)
        for key in ("token", "ketangpai_token", "value"):
            val = session.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        enc = session.get("ketangpai_token_encrypted")
        if isinstance(enc, str) and enc.strip():
            try:
                return ketangpai_client._decrypt_token(enc)
            except Exception:
                return None
        return None

    @staticmethod
    def _extract_login_secret(secret_payload: dict[str, Any]) -> tuple[str | None, str | None]:
        secret = _as_dict(secret_payload)
        account = secret.get("account") or secret.get("email") or secret.get("username")
        password = secret.get("password")
        if (not account or not password) and secret.get("ketangpai_credentials_encrypted"):
            try:
                decoded = json.loads(ketangpai_client._decrypt_token(str(secret["ketangpai_credentials_encrypted"])))
                account = account or decoded.get("account")
                password = password or decoded.get("password")
            except Exception:
                pass
        if account and password:
            return str(account), str(password)
        return None, None

    async def fetch_items(
        self,
        credential: CredentialRecord,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        token = self._extract_token(credential)
        if not token:
            raise AuthExpiredError("课堂派令牌缺失", code="missing_token")

        def _fetch_courses_sync() -> dict[str, Any]:
            sess = requests.Session()
            try:
                return ketangpai_client.fetch_courses("", session=sess, token=token)
            finally:
                sess.close()

        courses_res = await asyncio.to_thread(_fetch_courses_sync)
        if not courses_res.get("ok"):
            if courses_res.get("needs_reauth") or courses_res.get("code") == "needs_reauth":
                raise AuthExpiredError(str(courses_res.get("error") or "课堂派登录态已失效"), code="ktp_auth_expired")
            raise UpstreamTransientError(str(courses_res.get("error") or "课堂派课程获取失败"), code="ktp_course_error")

        courses = courses_res.get("courses") or []
        if not courses:
            return []

        fix_terms = [c["fixTerm"] for c in courses if c.get("fixTerm")]
        latest_term = max(fix_terms) if fix_terms else ""
        active_courses = [
            c for c in courses
            if (latest_term and c.get("fixTerm") == latest_term) or c.get("classending") == "0"
        ] or courses

        sem = course_semaphore or asyncio.Semaphore(self.capabilities.max_course_concurrency)

        async def _scan_course(course: dict[str, Any]) -> tuple[str, list[dict[str, Any]], bool]:
            cid = str(course["id"])
            cname = str(course.get("coursename") or "")
            async with sem:
                def _run() -> tuple[list[dict[str, Any]], bool]:
                    sess = requests.Session()
                    collected: list[dict[str, Any]] = []
                    ok = True
                    try:
                        for ctype in (4, 6):
                            scanned = ketangpai_client._scan_course_content(token, cid, cname, ctype, session=sess)
                            if scanned is None:
                                ok = False
                            else:
                                collected.extend(scanned)
                    finally:
                        sess.close()
                    return collected, ok

                try:
                    collected, ok = await asyncio.to_thread(_run)
                    return cid, collected, ok
                except ketangpai_client._KetangpaiAuthError as exc:
                    raise AuthExpiredError(str(exc), code="ktp_auth_expired") from exc

        results = await asyncio.gather(*(_scan_course(c) for c in active_courses))
        raw_items: list[dict[str, Any]] = []
        failed_courses: list[str] = []
        for cid, collected, ok in results:
            if not ok:
                failed_courses.append(cid)
            raw_items.extend(collected)

        if failed_courses:
            raise IncompleteSyncError(
                f"课堂派部分课程同步不完整 ({len(failed_courses)} 门)",
                code="ktp_incomplete_sync",
                failed_courses=failed_courses,
            )

        return _normalize_items(raw_items, platform=self.platform)

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        account, password = self._extract_login_secret(secret_payload)
        if not account or not password:
            raise ReauthRequiredError("未保存课堂派密码，无法自动续期", code="missing_secret")

        def _do_login() -> dict[str, Any]:
            payload = {
                "email": account,
                "password": ketangpai_client._encrypt_password(password),
                "encryption": 1,
                "remember": "1",
                "source_type": 1,
                "reqtimestamp": int(time_module.time() * 1000),
            }
            resp = requests.post(
                f"{ketangpai_client.BASE_URL}/UserApi/login",
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            return resp.json()

        try:
            data = await asyncio.to_thread(_do_login)
        except Exception as exc:
            raise UpstreamTransientError(
                f"课堂派续期网络异常: {type(exc).__name__}",
                code="ktp_renew_network_error",
            ) from exc

        if data.get("status") == 1 and isinstance(data.get("data"), dict) and data["data"].get("token"):
            return {"token": str(data["data"]["token"])}
        raise ReauthRequiredError(str(data.get("message") or "课堂派自动续期失败"), code="ktp_renew_failed")


class ZhihuishuAdapter:
    """PlatformAdapter for Zhihuishu (API fast path + optional browser fallback)."""

    platform = "zhihuishu"
    capabilities = PlatformCapabilities(
        supports_auto_renew=False,
        supports_async_http=True,
        requires_browser_fallback=True,
        readonly=True,
        max_course_concurrency=2,
        supports_item_types=("assignment", "exam", "quiz", "checkin", "material", "notice", "other"),
        retention_days=DEFAULT_RETENTION_DAYS,
    )

    def __init__(self, *, allow_browser_fallback: bool = False, data_dir: Any = None):
        self.allow_browser_fallback = bool(allow_browser_fallback)
        self._data_dir = data_dir

    def _extract_api_meta(self, credential: CredentialRecord) -> tuple[Any, list[dict[str, Any]], str | None]:
        cookies: Any = None
        course_meta: list[dict[str, Any]] = []
        username: str | None = None

        for payload in (_as_dict(credential.session_payload), _as_dict(credential.secret_payload)):
            if username is None and payload.get("username"):
                username = str(payload["username"])
            if cookies is None:
                if payload.get("cookies"):
                    cookies = payload["cookies"]
                elif isinstance(payload.get("value"), list):
                    cookies = payload["value"]
            if not course_meta and isinstance(payload.get("course_meta"), list):
                course_meta = payload["course_meta"]

        if username is None:
            try:
                db_path = db.resolve_db_path(self._data_dir)
                if db_path.exists():
                    user_row = db.UserRepo(self._data_dir).get_by_account_id(credential.account_id)
                    if user_row:
                        username = str(user_row["username"])
            except Exception:
                username = None

        if (not cookies or not course_meta) and username:
            try:
                disk_cookies, disk_meta = zhihuishu_browser.load_api_session_meta(username)
                if not cookies and disk_cookies:
                    cookies = disk_cookies
                if not course_meta and disk_meta:
                    course_meta = disk_meta
            except Exception:
                pass

        return cookies, course_meta, username

    async def fetch_items(
        self,
        credential: CredentialRecord,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        cookies, course_meta, username = self._extract_api_meta(credential)

        if cookies and course_meta:
            api_res = await asyncio.to_thread(
                zhihuishu_browser.fetch_assignments_via_api,
                cookies,
                course_meta,
            )
            if api_res is not None and getattr(api_res, "ok", False):
                if getattr(api_res, "partial", False) and getattr(api_res, "failed_courses", None):
                    raise IncompleteSyncError(
                        "智慧树部分课程 API 同步失败",
                        code="zhs_partial_sync",
                        failed_courses=list(api_res.failed_courses),
                    )
                return _normalize_items(list(api_res.items), platform=self.platform)

        if self.allow_browser_fallback and username:
            browser_res = await asyncio.to_thread(zhihuishu_browser.fetch_assignments, username)
            if browser_res is not None and getattr(browser_res, "ok", False):
                if getattr(browser_res, "partial", False) and getattr(browser_res, "failed_courses", None):
                    raise IncompleteSyncError(
                        "智慧树部分课程浏览器同步失败",
                        code="zhs_partial_sync",
                        failed_courses=list(browser_res.failed_courses),
                    )
                return _normalize_items(list(browser_res.items), platform=self.platform)

        raise ReauthRequiredError(
            "智慧树会话已失效或缺少 API 会话元数据，请重新登录",
            code="zhs_needs_reauth",
        )

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        raise ReauthRequiredError("智慧树不支持静默续期，请通过浏览器重新登录", code="renew_unsupported")


class TongjiOJAdapter:
    """Read-only PlatformAdapter for Tongji OJ (scrapes /index.php/assignments only)."""

    platform = "tongjioj"
    capabilities = PlatformCapabilities(
        supports_auto_renew=True,
        supports_async_http=False,
        requires_browser_fallback=False,
        readonly=True,
        max_course_concurrency=1,
        supports_item_types=("assignment",),
        retention_days=DEFAULT_RETENTION_DAYS,
    )

    @staticmethod
    def _extract_cookies(credential: CredentialRecord) -> dict[str, str] | None:
        session = _as_dict(credential.session_payload)
        cookies = session.get("cookies")
        if isinstance(cookies, dict) and cookies:
            return {str(k): str(v) for k, v in cookies.items()}
        enc = session.get("tongjioj_cookies_encrypted")
        if isinstance(enc, str) and enc.strip():
            try:
                raw = tongji_oj_client._get_fernet().decrypt(enc.encode("ascii")).decode("utf-8")
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed:
                    return {str(k): str(v) for k, v in parsed.items()}
            except Exception:
                return None
        cookie_str = session.get("tongjioj_cookie") or session.get("cookie")
        if isinstance(cookie_str, str) and cookie_str.strip():
            parsed_map: dict[str, str] = {}
            for pair in cookie_str.split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    if k.strip():
                        parsed_map[k.strip()] = v.strip()
            if parsed_map:
                return parsed_map
        return None

    @staticmethod
    def _extract_login_secret(secret_payload: dict[str, Any]) -> tuple[str | None, str | None, str]:
        secret = _as_dict(secret_payload)
        account = secret.get("username") or secret.get("account") or secret.get("student_id")
        password = secret.get("password")
        login_mode = str(secret.get("login_mode") or "iam")
        if (not account or not password) and secret.get("tongjioj_credentials_encrypted"):
            try:
                raw = tongji_oj_client._get_fernet().decrypt(
                    str(secret["tongjioj_credentials_encrypted"]).encode("ascii")
                ).decode("utf-8")
                decoded = json.loads(raw)
                account = account or decoded.get("username")
                password = password or decoded.get("password")
                login_mode = str(decoded.get("login_mode") or login_mode)
            except Exception:
                pass
        if account and password:
            return str(account), str(password), login_mode
        return None, None, login_mode

    async def fetch_items(
        self,
        credential: CredentialRecord,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        cookies = self._extract_cookies(credential)
        if not cookies:
            raise AuthExpiredError("同济 OJ 会话 Cookie 缺失", code="missing_cookies")

        selected_course = _as_dict(credential.secret_payload).get("selected_course")

        def _fetch_list_sync() -> list[dict[str, Any]]:
            sess = tongji_oj_client._oj_session()
            try:
                tongji_oj_client._restore_oj_cookies(sess, cookies)
                # Strictly read-only: only fetch top-level /index.php/assignments page.
                resp = sess.get(
                    tongji_oj_client.OJ_ASSIGNMENTS_URL,
                    timeout=(8, tongji_oj_client.settings.TONGJIOJ_READ_TIMEOUT_SECONDS),
                    allow_redirects=True,
                )
                if resp.status_code in (502, 503, 504):
                    raise UpstreamTransientError(f"同济 OJ 网关返回 HTTP {resp.status_code}", code=f"http_{resp.status_code}")
                if not tongji_oj_client._is_oj_authenticated_response(resp):
                    raise AuthExpiredError("同济 OJ 会话已过期", code="oj_session_expired")
                _, all_assignments = tongji_oj_client.parse_assignments_html(resp.text)
                return tongji_oj_client.build_assignment_todos(
                    all_assignments,
                    selected_course=selected_course,
                    now=now,
                )
            finally:
                sess.close()

        try:
            raw_items = await asyncio.to_thread(_fetch_list_sync)
        except (AuthExpiredError, ReauthRequiredError, UpstreamTransientError):
            raise
        except requests.RequestException as exc:
            raise UpstreamTransientError(
                f"同济 OJ 网络请求失败: {type(exc).__name__}",
                code="oj_request_error",
            ) from exc

        return _normalize_items(raw_items, platform=self.platform)

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        account, password, login_mode = self._extract_login_secret(secret_payload)
        if not account or not password:
            raise ReauthRequiredError("缺少同济 OJ 账号密码，无法自动续期", code="missing_secret")

        def _do_relogin() -> dict[str, str]:
            sess = tongji_oj_client._oj_session()
            try:
                if login_mode == "local":
                    r1 = sess.get(tongji_oj_client.OJ_LOCAL_LOGIN_URL, timeout=15, allow_redirects=True)
                    m_csrf = re.search(
                        r'name=["\']shj_csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
                        r1.text,
                    )
                    csrf_token = m_csrf.group(1) if m_csrf else sess.cookies.get("shjcsrftoken", "")
                    r2 = sess.post(
                        tongji_oj_client.OJ_LOCAL_LOGIN_URL,
                        data={"shj_csrf_token": csrf_token, "username": account, "password": password},
                        headers={"Referer": tongji_oj_client.OJ_LOCAL_LOGIN_URL, "Origin": tongji_oj_client.OJ_BASE_URL},
                        timeout=15,
                        allow_redirects=True,
                    )
                    if not tongji_oj_client._is_oj_authenticated_response(r2):
                        raise ReauthRequiredError("同济 OJ 平台账号密码失效", code="oj_local_login_failed")
                    return tongji_oj_client._session_cookies_dict(sess)

                # IAM login flow (stateless: does not touch legacy JSON or _pending_iam_sessions)
                r1 = sess.get(tongji_oj_client.OJ_IAM_LOGIN_URL, timeout=15, allow_redirects=True)
                if r1.status_code == 403 and urlsplit(str(r1.url)).hostname == "oj.tongji.edu.cn":
                    raise UpstreamTransientError("同济 OJ 拒绝了服务器访问 (HTTP 403)", code="http_403")
                if tongji_oj_client._is_oj_authenticated_response(r1) and "/index.php/dashboard" in str(r1.url):
                    return tongji_oj_client._session_cookies_dict(sess)

                authn_lc_key, sp_chain_code = tongji_oj_client._extract_iam_page_params(r1.text, str(r1.url))
                if not authn_lc_key or not sp_chain_code:
                    raise UpstreamTransientError("无法解析同济统一身份认证页面参数", code="iam_parse_error")

                encrypted_pwd = tongji_oj_client._encrypt_rsa_password(password)
                action_url = f"{tongji_oj_client.IAM_BASE_URL}/idp/authcenter/ActionAuthChain?authnLcKey={authn_lc_key}"
                form_payload = {
                    "j_username": account,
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
                        "Accept": tongji_oj_client.IAM_AJAX_ACCEPT,
                        "Referer": str(r1.url),
                        "Origin": tongji_oj_client.IAM_BASE_URL,
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    timeout=15,
                )
                auth_res = tongji_oj_client._parse_iam_ajax_response(r2)
                if not auth_res or str(auth_res.get("loginFailed")).lower() != "false":
                    raise ReauthRequiredError("同济 OJ 需要重新认证或加强认证", code="oj_iam_reauth_required")

                resolved_user = str(auth_res.get("j_username") or account)
                engine_url = (
                    f"{tongji_oj_client.IAM_BASE_URL}/idp/AuthnEngine?"
                    f"currentAuth=urn_oasis_names_tc_SAML_2.0_ac_classes_BAMUsernamePassword"
                    f"&authnLcKey={authn_lc_key}&entityId={tongji_oj_client.IAM_ENTITY_ID}"
                )
                r3 = sess.post(
                    engine_url,
                    data=dict(form_payload, j_username=resolved_user),
                    headers={"Referer": str(r1.url), "Origin": tongji_oj_client.IAM_BASE_URL},
                    timeout=20,
                    allow_redirects=True,
                )
                if not tongji_oj_client._is_oj_authenticated_response(r3):
                    r_check = sess.get(tongji_oj_client.OJ_DASHBOARD_URL, timeout=15, allow_redirects=True)
                    if not tongji_oj_client._is_oj_authenticated_response(r_check):
                        raise ReauthRequiredError("同济 OJ 会话建立失败，请重新登录", code="oj_session_failed")
                return tongji_oj_client._session_cookies_dict(sess)
            finally:
                sess.close()

        try:
            cookies = await asyncio.to_thread(_do_relogin)
        except (ReauthRequiredError, UpstreamTransientError):
            raise
        except requests.RequestException as exc:
            raise UpstreamTransientError(
                f"同济 OJ 续期网络失败: {type(exc).__name__}",
                code="oj_renew_network_error",
            ) from exc

        if not cookies:
            raise ReauthRequiredError("同济 OJ 续期未返回有效会话", code="oj_empty_cookies")
        return {"cookies": cookies}


PLATFORM_ADAPTER_CLASSES: dict[str, type] = {
    "canvas": CanvasAdapter,
    "haoke": HaokeAdapter,
    "zhixuemeng": ZhixuemengAdapter,
    "zhihuishu": ZhihuishuAdapter,
    "ketangpai": KetangpaiAdapter,
    "tongjioj": TongjiOJAdapter,
}


def build_default_adapters(
    *,
    allow_zhihuishu_browser_fallback: bool = False,
    data_dir: Any = None,
) -> dict[str, PlatformAdapter]:
    """Instantiate and return the default registry of all 6 PlatformAdapters."""
    adapters: dict[str, PlatformAdapter] = {
        "canvas": CanvasAdapter(),
        "haoke": HaokeAdapter(),
        "zhixuemeng": ZhixuemengAdapter(),
        "zhihuishu": ZhihuishuAdapter(
            allow_browser_fallback=allow_zhihuishu_browser_fallback,
            data_dir=data_dir,
        ),
        "ketangpai": KetangpaiAdapter(),
        "tongjioj": TongjiOJAdapter(),
    }
    return adapters


__all__ = [
    "CANONICAL_PLATFORMS",
    "CanvasAdapter",
    "HaokeAdapter",
    "KetangpaiAdapter",
    "PLATFORM_ADAPTER_CLASSES",
    "TongjiOJAdapter",
    "ZhihuishuAdapter",
    "ZhixuemengAdapter",
    "build_default_adapters",
]
