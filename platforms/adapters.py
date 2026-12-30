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
    SchemaAnomalyError,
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
import sync_credibility
import tongji_oj_client
import zhihuishu_browser
import zhixuemeng_client

logger = logging.getLogger(__name__)

_ORIG_OJ_SCAN_HTML = tongji_oj_client._scan_assignments_html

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


def _response_content_type(resp: Any) -> str | None:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    try:
        ct = headers.get("Content-Type") or headers.get("content-type")
        return ct if isinstance(ct, str) else None
    except Exception:
        return None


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
        content_type: str | None = None

        used_async_client = False
        if http_client is not None:
            try:
                resp = await http_client.get(feed_url, follow_redirects=False)
                status_code = int(getattr(resp, "status_code", 200))
                body_text = str(getattr(resp, "text", ""))
                content_type = _response_content_type(resp)
                used_async_client = True
            except TypeError:
                # FallbackAsyncHttpClient or minimal mock transport without follow_redirects
                try:
                    resp = await http_client.get(feed_url)
                    status_code = int(getattr(resp, "status_code", 200))
                    body_text = str(getattr(resp, "text", ""))
                    content_type = _response_content_type(resp)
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
            content_type = _response_content_type(resp)

        if status_code in (401, 403):
            raise ReauthRequiredError("Canvas 日历链接认证失效，请重新配置", code=f"http_{status_code}")
        if status_code != 200:
            raise UpstreamTransientError(f"Canvas 日历源返回 HTTP {status_code}", code=f"http_{status_code}")

        # Catch HTTP 200 HTML / login pages immediately even if _parse_ical is mocked.
        if sync_credibility.looks_like_html(body_text, content_type=content_type):
            anomaly = sync_credibility.classify_http_200_anomaly(
                body_text,
                expected_kind="ical",
                content_type=content_type,
            )
            if anomaly is not None:
                raise SchemaAnomalyError(
                    anomaly.message,
                    code=anomaly.anomaly_code,
                    anomaly_code=anomaly.anomaly_code,
                    detail=anomaly.detail,
                )

        try:
            raw_items = await asyncio.to_thread(canvas_auth._parse_ical, body_text)
        except SchemaAnomalyError:
            raise
        except Exception as exc:
            anomaly = sync_credibility.classify_http_200_anomaly(
                body_text,
                expected_kind="ical",
                content_type=content_type,
            )
            if anomaly is not None:
                raise SchemaAnomalyError(
                    anomaly.message,
                    code=anomaly.anomaly_code,
                    anomaly_code=anomaly.anomaly_code,
                    detail=anomaly.detail or str(exc),
                ) from exc
            raise SchemaAnomalyError(
                f"Canvas iCal 解析异常，已保留上次数据 ({type(exc).__name__})",
                code="invalid_ical_payload",
                anomaly_code="invalid_ical_payload",
                detail=str(exc),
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
        except SchemaAnomalyError:
            raise
        except haoke_client._IncompleteCourses as exc:
            normalized_partial = _normalize_items(list(exc.items or []), platform=self.platform)
            raise IncompleteSyncError(
                str(exc) or "好课部分课程同步失败",
                code="haoke_incomplete_sync",
                failed_courses=list(exc.failed_courses or []),
                confirmed_scopes=list(getattr(exc, "confirmed_scopes", []) or []),
                unconfirmed_scopes=list(getattr(exc, "unconfirmed_scopes", []) or []),
                partial_items=[it.to_dict() for it in normalized_partial],
                directory_confirmed=True,
                expected_scope_count=getattr(exc, "expected_scope_count", None),
            ) from exc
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

        try:
            token = await asyncio.to_thread(haoke_client._login, haoke_user, password)
        except SchemaAnomalyError:
            raise
        except haoke_client.HaokeApiError as exc:
            raise UpstreamTransientError(str(exc), code="haoke_api_error") from exc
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

        def _fetch_courses_sync() -> tuple[list[str], dict[str, str]]:
            all_records: list[dict[str, Any]] = []
            page = 1
            while page <= zhixuemeng_client.MAX_COURSE_PAGES:
                params = {"pageSize": "10000", "username": zxm_username}
                if page > 1:
                    params["pageNo"] = str(page)
                resp = requests.get(
                    f"{zhixuemeng_client.BASE_URL}/edu/eduCourseUser/list",
                    params=params,
                    headers={"X-Access-Token": token},
                    timeout=15,
                )
                status = getattr(resp, "status_code", 200)
                if status in (401, 403):
                    raise AuthExpiredError(f"智学盟课程接口返回 HTTP {status}", code=f"http_{status}")
                if isinstance(status, int) and status >= 400:
                    raise UpstreamTransientError(f"智学盟课程接口返回 HTTP {status}", code=f"http_{status}")
                data = zhixuemeng_client._parse_json_response(resp)
                if not data.get("success"):
                    if zhixuemeng_client._is_auth_expired_response(data, http_status=status):
                        raise AuthExpiredError(data.get("message", "智学盟登录态已失效"), code="zxm_auth_expired")
                    raise UpstreamTransientError(data.get("message", "获取智学盟课程列表失败"), code="zxm_course_error")
                result_obj = data.get("result")
                if not isinstance(result_obj, dict) or "records" not in result_obj or not isinstance(result_obj["records"], list):
                    raise SchemaAnomalyError(
                        "智学盟课程列表结构异常，已保留上次数据",
                        code="schema_invalid_course_list",
                        anomaly_code="schema_invalid_course_list",
                    )
                records = result_obj["records"]
                if records:
                    anomaly = sync_credibility.validate_non_empty_records_schema(
                        records,
                        [("courseCode",)],
                        entity_name="zhixuemeng_courses",
                    )
                    if anomaly is not None:
                        raise SchemaAnomalyError(
                            anomaly.message,
                            code=anomaly.anomaly_code,
                            anomaly_code=anomaly.anomaly_code,
                        )
                all_records.extend(records)
                if not zhixuemeng_client._jeecg_has_more_pages(result_obj, page, len(records), len(all_records)):
                    break
                if page >= zhixuemeng_client.MAX_COURSE_PAGES:
                    raise UpstreamTransientError("智学盟课程列表分页超出上限", code="pagination_overflow")
                page += 1

            course_names = {
                str(rec["courseCode"]): str(rec.get("courseName") or rec["courseCode"])
                for rec in all_records
                if rec.get("courseCode")
            }
            return zhixuemeng_client._select_active_course_codes(all_records), course_names

        try:
            course_codes, course_names = await asyncio.to_thread(_fetch_courses_sync)
        except (AuthExpiredError, ReauthRequiredError, SchemaAnomalyError, UpstreamTransientError):
            raise
        except Exception as exc:
            raise UpstreamTransientError(
                f"智学盟课程获取失败: {type(exc).__name__}",
                code="zxm_request_error",
            ) from exc

        sem = course_semaphore or asyncio.Semaphore(self.capabilities.max_course_concurrency)

        async def _scan_one(
            cc: str,
        ) -> tuple[str, list[dict[str, Any]] | None, SchemaAnomalyError | None, str | None, str | None]:
            async with sem:
                def _run_scan():
                    sess = requests.Session()
                    try:
                        try:
                            return zhixuemeng_client._scan_course(token, cc, session=sess, raise_on_error=True)
                        except TypeError:
                            try:
                                return zhixuemeng_client._scan_course(token, cc, session=sess)
                            except TypeError:
                                return zhixuemeng_client._scan_course(token, cc)
                    finally:
                        sess.close()

                try:
                    res = await asyncio.to_thread(_run_scan)
                    if res is None:
                        return cc, None, None, "课程作业获取失败", "course_fetch_failed"
                    return cc, res, None, None, None
                except zhixuemeng_client._ZxmAuthError as exc:
                    raise AuthExpiredError(str(exc), code="zxm_auth_expired") from exc
                except SchemaAnomalyError as exc:
                    return cc, None, exc, str(exc), exc.anomaly_code
                except zhixuemeng_client._ZxmCourseError as exc:
                    return cc, None, None, exc.reason, exc.error_code

        scan_results = await asyncio.gather(*(_scan_one(cc) for cc in course_codes))
        raw_items: list[dict[str, Any]] = []
        confirmed_scopes: list[dict[str, Any]] = []
        unconfirmed_scopes: list[dict[str, Any]] = []
        failed_courses: list[str] = []
        schema_errors: list[SchemaAnomalyError] = []

        for cc, course_items, schema_exc, reason, err_code in scan_results:
            cc_str = str(cc)
            cname = course_names.get(cc_str) or cc_str
            if course_items is None:
                failed_courses.append(cname)
                if schema_exc is not None:
                    schema_errors.append(schema_exc)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=cc_str,
                        name=cname,
                        status="unconfirmed",
                        reason=reason or "课程作业获取失败",
                        error_code=err_code or "course_fetch_failed",
                    ).to_dict()
                )
            else:
                confirmed_scopes.append(
                    sync_credibility.SyncScope(id=cc_str, name=cname, status="confirmed").to_dict()
                )
                raw_items.extend(course_items)

        if failed_courses:
            if not confirmed_scopes and len(schema_errors) == len(failed_courses) and schema_errors:
                raise schema_errors[0]
            normalized_partial = _normalize_items(raw_items, platform=self.platform)
            raise IncompleteSyncError(
                f"智学盟部分课程同步失败 ({len(failed_courses)} 门)",
                code="zxm_incomplete_sync",
                failed_courses=failed_courses,
                confirmed_scopes=confirmed_scopes,
                unconfirmed_scopes=unconfirmed_scopes,
                partial_items=[it.to_dict() for it in normalized_partial],
                directory_confirmed=True,
                expected_scope_count=len(course_codes),
                anomaly_code=schema_errors[0].anomaly_code if schema_errors else None,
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
            status = getattr(resp, "status_code", 200)
            if isinstance(status, int) and (status == 429 or status >= 500):
                raise UpstreamTransientError(f"智学盟续期服务暂不可用 (HTTP {status})", code=f"http_{status}")
            if isinstance(status, int) and status in (401, 403):
                raise ReauthRequiredError("智学盟账号或密码错误", code=f"http_{status}")
            return zhixuemeng_client._parse_json_response(resp)

        try:
            data = await asyncio.to_thread(_do_login)
        except (ReauthRequiredError, SchemaAnomalyError, UpstreamTransientError):
            raise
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
            if courses_res.get("schema_anomaly"):
                anomaly_code = str(courses_res.get("code") or "schema_anomaly")
                raise SchemaAnomalyError(
                    str(courses_res.get("error") or "课堂派课程列表结构异常"),
                    code=anomaly_code,
                    anomaly_code=anomaly_code,
                )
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

        async def _scan_course(
            course: dict[str, Any],
        ) -> tuple[str, str, list[dict[str, Any]], bool, SchemaAnomalyError | None, str | None, str | None]:
            cid = str(course["id"])
            cname = str(course.get("coursename") or cid)
            async with sem:
                def _run():
                    sess = requests.Session()
                    collected: list[dict[str, Any]] = []
                    ok = True
                    schema_exc: SchemaAnomalyError | None = None
                    reason: str | None = None
                    err_code: str | None = None
                    try:
                        for ctype in (4, 6):
                            try:
                                try:
                                    scanned = ketangpai_client._scan_course_content(
                                        token, cid, cname, ctype, session=sess, raise_on_error=True
                                    )
                                except TypeError:
                                    scanned = ketangpai_client._scan_course_content(
                                        token, cid, cname, ctype, session=sess
                                    )
                            except ketangpai_client._IncompleteCoursePages as exc:
                                ok = False
                                reason = reason or exc.reason
                                err_code = err_code or exc.error_code
                                collected.extend(exc.items)
                                continue
                            except SchemaAnomalyError as exc:
                                ok = False
                                schema_exc = schema_exc or exc
                                reason = reason or str(exc)
                                err_code = err_code or exc.anomaly_code
                                continue
                            except ketangpai_client._KetangpaiCourseError as exc:
                                ok = False
                                reason = reason or exc.reason
                                err_code = err_code or exc.error_code
                                continue
                            if scanned is None:
                                ok = False
                                reason = reason or "课程任务获取失败"
                                err_code = err_code or "course_fetch_failed"
                            else:
                                collected.extend(scanned)
                    finally:
                        sess.close()
                    return collected, ok, schema_exc, reason, err_code

                try:
                    collected, ok, schema_exc, reason, err_code = await asyncio.to_thread(_run)
                    return cid, cname, collected, ok, schema_exc, reason, err_code
                except ketangpai_client._KetangpaiAuthError as exc:
                    raise AuthExpiredError(str(exc), code="ktp_auth_expired") from exc

        results = await asyncio.gather(*(_scan_course(c) for c in active_courses))
        raw_items: list[dict[str, Any]] = []
        confirmed_scopes: list[dict[str, Any]] = []
        unconfirmed_scopes: list[dict[str, Any]] = []
        failed_courses: list[str] = []
        schema_errors: list[SchemaAnomalyError] = []

        for cid, cname, collected, ok, schema_exc, reason, err_code in results:
            if ok:
                confirmed_scopes.append(
                    sync_credibility.SyncScope(id=cid, name=cname, status="confirmed").to_dict()
                )
                raw_items.extend(collected)
            else:
                failed_courses.append(cname)
                if schema_exc is not None:
                    schema_errors.append(schema_exc)
                else:
                    raw_items.extend(collected)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=cid,
                        name=cname,
                        status="unconfirmed",
                        reason=reason or "课程任务获取失败",
                        error_code=err_code or "course_fetch_failed",
                    ).to_dict()
                )

        if failed_courses:
            if not confirmed_scopes and len(schema_errors) == len(failed_courses) and schema_errors:
                raise schema_errors[0]
            normalized_partial = _normalize_items(raw_items, platform=self.platform)
            raise IncompleteSyncError(
                f"课堂派部分课程同步不完整 ({len(failed_courses)} 门)",
                code="ktp_incomplete_sync",
                failed_courses=failed_courses,
                confirmed_scopes=confirmed_scopes,
                unconfirmed_scopes=unconfirmed_scopes,
                partial_items=[it.to_dict() for it in normalized_partial],
                directory_confirmed=True,
                expected_scope_count=len(active_courses),
                anomaly_code=schema_errors[0].anomaly_code if schema_errors else None,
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
            status = getattr(resp, "status_code", 200)
            if isinstance(status, int) and (status == 429 or status >= 500):
                raise UpstreamTransientError(f"课堂派续期服务暂不可用 (HTTP {status})", code=f"http_{status}")
            if isinstance(status, int) and status in (401, 403):
                raise ReauthRequiredError("课堂派账号或密码错误", code=f"http_{status}")
            return ketangpai_client._parse_json_response(resp)

        try:
            data = await asyncio.to_thread(_do_login)
        except (ReauthRequiredError, SchemaAnomalyError, UpstreamTransientError):
            raise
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

    def _handle_fetch_result(self, res: Any, *, source_label: str) -> list[NormalizedPlatformItem] | None:
        if res is None:
            return None
        res_state = getattr(res, "sync_state", None)
        res_ok = bool(getattr(res, "ok", False))
        anomaly_code = getattr(res, "anomaly_code", None)
        anomaly_msg = getattr(res, "anomaly_message", None)
        err_msg = getattr(res, "error_message", None)

        if res_state == "auth_expired":
            raise ReauthRequiredError(
                str(err_msg or "智慧树登录态已失效，请重新登录"),
                code="zhs_needs_reauth",
            )

        if res_state == "schema_anomaly" or (not res_ok and anomaly_code):
            code = str(anomaly_code or "schema_anomaly")
            raise SchemaAnomalyError(
                str(anomaly_msg or err_msg or f"智慧树{source_label}返回数据结构异常，已保留上次数据"),
                code=code,
                anomaly_code=code,
            )

        if not res_ok:
            if res_state == "transient_failure":
                raise UpstreamTransientError(
                    str(err_msg or f"智慧树{source_label}抓取失败"),
                    code=str(getattr(res, "error_code", None) or "zhs_fetch_failed"),
                )
            return None

        partial = bool(getattr(res, "partial", False))
        failed_courses = list(getattr(res, "failed_courses", []) or [])
        unconfirmed_scopes = list(getattr(res, "unconfirmed_scopes", []) or [])
        confirmed_scopes = list(getattr(res, "confirmed_scopes", []) or [])
        if partial and (failed_courses or unconfirmed_scopes):
            normalized_partial = _normalize_items(list(getattr(res, "items", []) or []), platform=self.platform)
            raise IncompleteSyncError(
                str(err_msg or f"智慧树部分课程{source_label}同步失败"),
                code="zhs_partial_sync",
                failed_courses=failed_courses,
                confirmed_scopes=confirmed_scopes,
                unconfirmed_scopes=unconfirmed_scopes,
                partial_items=[it.to_dict() for it in normalized_partial],
                directory_confirmed=getattr(res, "directory_confirmed", True),
                expected_scope_count=getattr(res, "expected_scope_count", None),
                anomaly_code=anomaly_code,
            )

        return _normalize_items(list(getattr(res, "items", []) or []), platform=self.platform)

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
            handled = self._handle_fetch_result(api_res, source_label=" API ")
            if handled is not None:
                return handled

        if self.allow_browser_fallback and username:
            browser_res = await asyncio.to_thread(zhihuishu_browser.fetch_assignments, username)
            handled = self._handle_fetch_result(browser_res, source_label="浏览器")
            if handled is not None:
                return handled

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
                status = getattr(resp, "status_code", 200)
                if status in (429, 500, 502, 503, 504) or (isinstance(status, int) and status >= 500):
                    raise UpstreamTransientError(f"同济 OJ 网关返回 HTTP {status}", code=f"http_{status}")
                if not tongji_oj_client._is_oj_authenticated_response(resp):
                    raise AuthExpiredError("同济 OJ 会话已过期", code="oj_session_expired")

                if tongji_oj_client._scan_assignments_html is _ORIG_OJ_SCAN_HTML:
                    detail = tongji_oj_client._scan_assignments_html_detailed(resp.text)
                else:
                    courses_raw, assignments_raw, failed_raw, recognized_raw = tongji_oj_client._scan_assignments_html(resp.text)
                    failed_set = set(failed_raw or ())
                    course_names = {str(c.get("id")): str(c.get("name") or c.get("id")) for c in (courses_raw or []) if isinstance(c, dict) and c.get("id") is not None}
                    confirmed_list = [
                        sync_credibility.SyncScope(id=str(c["id"]), name=str(c.get("name") or c["id"]), status="confirmed").to_dict()
                        for c in (courses_raw or [])
                        if isinstance(c, dict) and c.get("id") is not None and str(c["id"]) not in failed_set
                    ]
                    unconfirmed_list = [
                        sync_credibility.SyncScope(
                            id=str(fc),
                            name=course_names.get(str(fc), str(fc)),
                            status="unconfirmed",
                            reason="课程作业列表解析不完整",
                            error_code="course_table_missing",
                        ).to_dict()
                        for fc in sorted(failed_set)
                    ]
                    detail = {
                        "courses": courses_raw or [],
                        "assignments": assignments_raw or [],
                        "failed_courses": failed_set,
                        "confirmed_scopes": confirmed_list,
                        "unconfirmed_scopes": unconfirmed_list,
                        "recognized": bool(recognized_raw),
                        "truncated": False,
                        "directory_confirmed": bool(recognized_raw),
                        "anomaly_code": None if recognized_raw else "unrecognized_page_structure",
                        "anomaly_message": None if recognized_raw else "同济OJ作业列表结构异常，已保留上次数据",
                        "all_shifted": False,
                    }

                recognized = bool(detail.get("recognized"))
                all_shifted = bool(detail.get("all_shifted"))
                truncated = bool(detail.get("truncated"))
                confirmed_scopes = list(detail.get("confirmed_scopes") or [])
                unconfirmed_scopes = list(detail.get("unconfirmed_scopes") or [])
                failed_courses = set(detail.get("failed_courses") or ())
                courses = list(detail.get("courses") or [])
                all_assignments = list(detail.get("assignments") or [])

                if not recognized or all_shifted or (truncated and not confirmed_scopes):
                    anomaly_code = str(detail.get("anomaly_code") or "unrecognized_page_structure")
                    raise SchemaAnomalyError(
                        str(detail.get("anomaly_message") or "同济OJ作业列表结构异常，已保留上次数据"),
                        code=anomaly_code,
                        anomaly_code=anomaly_code,
                    )

                todos = tongji_oj_client.build_assignment_todos(
                    all_assignments,
                    selected_course=selected_course,
                    now=now,
                )

                if failed_courses or unconfirmed_scopes:
                    normalized_partial = _normalize_items(todos, platform=self.platform)
                    failed_names = [s["name"] for s in unconfirmed_scopes if s.get("name")] or sorted(str(c) for c in failed_courses)
                    raise IncompleteSyncError(
                        f"同济 OJ 部分课程解析不完整 ({len(failed_names)} 门)",
                        code="oj_incomplete_sync",
                        failed_courses=failed_names,
                        confirmed_scopes=confirmed_scopes,
                        unconfirmed_scopes=unconfirmed_scopes,
                        partial_items=[it.to_dict() for it in normalized_partial],
                        directory_confirmed=bool(detail.get("directory_confirmed", True)),
                        expected_scope_count=len(courses) if courses else None,
                        anomaly_code=detail.get("anomaly_code"),
                    )

                return todos
            finally:
                sess.close()

        try:
            raw_items = await asyncio.to_thread(_fetch_list_sync)
        except (AuthExpiredError, ReauthRequiredError, SchemaAnomalyError, IncompleteSyncError, UpstreamTransientError):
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
