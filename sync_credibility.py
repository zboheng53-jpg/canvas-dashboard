"""Single-source-of-truth 6-platform sync credibility model and evaluator.

This module centralizes:
- The 6 explicit sync states:
  ``complete_success``, ``complete_empty``, ``partial_success``,
  ``transient_failure``, ``auth_expired``, ``schema_anomaly``.
- Course/feed scope completeness structures (``SyncScope``, ``SyncOutcome``).
- Shared HTTP-200 login HTML / invalid envelope / renamed-field anomaly checks
  reused across all 6 platform clients.
- Pure, zero-I/O evaluators (``evaluate_platform``, ``evaluate_all``) plus
  single-read convenience wrappers (``evaluate_user``,
  ``calendar_eligibility_report``) shared by Web, Agent/MCP, and Calendar.
- Concise Chinese UI copy rules so Web overview, Connections detail, Agent/MCP,
  and Calendar never diverge or claim ``全部清零`` while any source is unconfirmed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import re
from typing import Any, Iterable, Mapping

from time_semantics import SHANGHAI_TZ, now_shanghai, to_shanghai

CST = SHANGHAI_TZ

PLATFORMS: tuple[str, ...] = (
    "canvas",
    "haoke",
    "zhixuemeng",
    "zhihuishu",
    "ketangpai",
    "tongjioj",
)

PLATFORM_LABELS: dict[str, str] = {
    "canvas": "Canvas",
    "haoke": "好课",
    "zhixuemeng": "智学盟",
    "zhihuishu": "智慧树",
    "ketangpai": "课堂派",
    "tongjioj": "同济OJ",
}

PLATFORM_SCOPE_KINDS: dict[str, str] = {
    "canvas": "feed",
    "haoke": "course",
    "zhixuemeng": "course",
    "zhihuishu": "course",
    "ketangpai": "course",
    "tongjioj": "course",
}

# Shared (aging_hours, stale_hours) thresholds across Web, Agent/MCP, and Calendar.
PLATFORM_STALE_THRESHOLDS: dict[str, tuple[int, int]] = {
    "canvas": (2, 6),
    "haoke": (2, 6),
    "zhixuemeng": (2, 6),
    "ketangpai": (2, 6),
    "tongjioj": (2, 6),
    "zhihuishu": (12, 24),
}

SYNC_STATES: tuple[str, ...] = (
    "complete_success",
    "complete_empty",
    "partial_success",
    "transient_failure",
    "auth_expired",
    "schema_anomaly",
)
SYNC_STATE_SET: frozenset[str] = frozenset(SYNC_STATES)
COMPLETE_SYNC_STATES: frozenset[str] = frozenset({"complete_success", "complete_empty"})

CONNECTION_STATES: frozenset[str] = frozenset({
    "unconfigured",
    "connected",
    "disconnected",
    "needs_reauth",
})

PARTIAL_ERROR_CODES: frozenset[str] = frozenset({
    "sync_incomplete",
    "partial_fetch",
    "zhs_partial_sync",
    "incomplete_sync",
    "zxm_incomplete_sync",
    "ktp_incomplete_sync",
})

AUTH_ERROR_CODES: frozenset[str] = frozenset({
    "needs_reauth",
    "auth_expired",
    "token_expired",
    "unauthorized",
    "zhs_needs_reauth",
    "haoke_auth_expired",
    "zxm_auth_expired",
    "ktp_auth_expired",
    "oj_session_expired",
    "oj_iam_reauth_required",
})

SCHEMA_ERROR_PREFIXES: tuple[str, ...] = (
    "schema_",
    "http_200_html",
    "http_200_unexpected_html",
    "unexpected_html",
    "invalid_ical",
    "truncated_ical",
    "truncated_html",
    "invalid_json",
    "empty_json",
    "empty_ical",
    "empty_html",
    "unexpected_json",
    "missing_required_",
    "unrecognized_page",
)

CREDIBILITY_PRIORITY: dict[str, int] = {
    "auth_expired": 1,
    "schema_anomaly": 2,
    "partial": 3,
    "transient_error": 4,
    "stale": 5,
    "unconfirmed": 6,
    "disconnected": 7,
    "confirmed": 99,
    "confirmed_empty": 99,
    "unconfigured": 100,
}

COPY_ALL_CLEAR = "全部清零"
COPY_UNCONFIRMED_EMPTY = "暂无已确认待办，部分来源尚未更新"

_HTML_LEAD_RE = re.compile(
    r"^\s*(?:<!doctype\s+html\b|<html\b|<head\b|<body\b|<meta\b|<title\b|<script\b|<form\b|<!--.*?<(?:!doctype|html|head|body|form|div|script)\b)",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<(?:!doctype\s+html|html|head|body|form|input|div|title)\b", re.IGNORECASE)
_LOGIN_PASSWORD_INPUT_RE = re.compile(
    r"<input\b[^>]*\btype\s*=\s*['\"]?password['\"]?",
    re.IGNORECASE,
)
_LOGIN_FORM_ACTION_RE = re.compile(
    r"<form\b[^>]*\baction\s*=\s*['\"][^'\"]*(?:/cas/login|/login(?!/logout)|u_login|actionauthchain|unified_certification|shibboleth|passport\.zhihuishu\.com|iam\.tongji\.edu\.cn)[^'\"]*['\"]",
    re.IGNORECASE,
)
_LOGIN_TITLE_RE = re.compile(
    r"<title\b[^>]*>[^<]*(?:\blog\s*in\b|\bsign\s*in\b|\blogin\b|登录|统一身份认证|身份认证)[^<]*</title>",
    re.IGNORECASE,
)
_LOGIN_REDIRECT_RE = re.compile(
    r"(?:<meta\b[^>]*http-equiv\s*=\s*['\"]?refresh['\"]?[^>]*url\s*=\s*[^'\">]*(?:/cas/login|/login(?!/logout)|passport\.zhihuishu\.com|iam\.tongji\.edu\.cn|unified_certification)"
    r"|(?:window\.)?location(?:\.href|\.replace)?\s*(?:=|\()\s*['\"][^'\"]*(?:/cas/login|/login(?!/logout)|passport\.zhihuishu\.com|iam\.tongji\.edu\.cn|unified_certification))",
    re.IGNORECASE,
)
_LOGIN_SSO_HREF_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*['\"][^'\"]*(?:unified_certification|passport\.zhihuishu\.com/login|iam\.tongji\.edu\.cn/idp|/cas/login)[^'\"]*['\"]",
    re.IGNORECASE,
)
_NON_HTML_ENDPOINT_LOGIN_PHRASES: tuple[str, ...] = (
    "请登录",
    "请重新登录",
    "账号登录",
    "密码登录",
    "扫码登录",
    "登录已过期",
    "登录失效",
    "会话已过期",
)


# ---------------------------------------------------------------------------
# Structured Scope, Outcome, and Payload Anomaly Types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SyncScope:
    """One verifiable sync scope (a course or a single feed)."""

    id: str
    name: str = ""
    status: str = "confirmed"  # "confirmed" | "unconfirmed"
    reason: str | None = None
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        clean_id = str(self.id)
        clean_name = str(self.name or clean_id)
        data: dict[str, Any] = {"id": clean_id, "name": clean_name}
        if self.status != "confirmed":
            if self.reason:
                data["reason"] = str(self.reason)[:200]
            if self.error_code:
                data["error_code"] = str(self.error_code)[:80]
        return data


@dataclass(frozen=True)
class PayloadAnomaly:
    """Structured anomaly returned by HTTP-200 / schema validation helpers."""

    anomaly_code: str
    message: str
    is_login_html: bool = False
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "anomaly_code": self.anomaly_code,
            "message": self.message,
            "is_login_html": bool(self.is_login_html),
            "detail": self.detail,
        }


@dataclass
class SyncOutcome:
    """Structured outcome produced by any of the 6 platform sync runners."""

    platform: str
    sync_state: str
    has_cache: bool = False
    scope_kind: str | None = None
    directory_confirmed: bool | None = None
    expected_scope_count: int | None = None
    confirmed_scopes: list[dict[str, Any]] = field(default_factory=list)
    unconfirmed_scopes: list[dict[str, Any]] = field(default_factory=list)
    item_counts: dict[str, int] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None
    anomaly_code: str | None = None
    anomaly_message: str | None = None
    next_retry_at: str | None = None
    needs_reauth: bool = False

    def __post_init__(self) -> None:
        if self.platform not in PLATFORM_LABELS:
            raise ValueError(f"unsupported platform: {self.platform!r}")
        if self.sync_state not in SYNC_STATE_SET:
            raise ValueError(f"unsupported sync_state: {self.sync_state!r}")
        if self.scope_kind is None:
            self.scope_kind = PLATFORM_SCOPE_KINDS[self.platform]
        if self.sync_state == "auth_expired":
            self.needs_reauth = True
        self.confirmed_scopes = _normalize_scopes(self.confirmed_scopes, confirmed=True)
        self.unconfirmed_scopes = _normalize_scopes(self.unconfirmed_scopes, confirmed=False)
        self.item_counts = _normalize_item_counts(self.item_counts)
        if self.directory_confirmed is False:
            if self.sync_state in COMPLETE_SYNC_STATES:
                raise ValueError("cannot report complete sync when directory_confirmed is False")
            self.expected_scope_count = None
        if self.is_complete:
            if self.needs_reauth or self.error_code in AUTH_ERROR_CODES:
                self.sync_state = "auth_expired"
                self.needs_reauth = True
            elif self.anomaly_code or _is_schema_error_code(self.error_code):
                self.sync_state = "schema_anomaly"
            elif (self.error_code in PARTIAL_ERROR_CODES or
                  not scopes_complete(self.expected_scope_count, self.confirmed_scopes, self.unconfirmed_scopes)):
                # A caller claiming full coverage did not merge unconfirmed items.
                # Reject its cache altogether, unlike an intentional partial merge.
                self.sync_state = "schema_anomaly"
                self.anomaly_code = "inconsistent_scope_coverage"
                self.anomaly_message = "同步范围与确认结果不一致，需重新同步"

    @property
    def is_complete(self) -> bool:
        return self.sync_state in COMPLETE_SYNC_STATES

    def to_record_kwargs(self) -> dict[str, Any]:
        """Convert to keyword arguments compatible with ``platform_sync.record_result``."""
        return {
            "ok": self.is_complete,
            "has_cache": bool(self.has_cache),
            "cached": False,
            "partial": self.sync_state == "partial_success",
            "needs_reauth": bool(self.needs_reauth or self.sync_state == "auth_expired"),
            "error_code": self.error_code or self.anomaly_code,
            "error_message": self.error_message or self.anomaly_message,
            "failed_courses": [s["name"] or s["id"] for s in self.unconfirmed_scopes],
            "sync_state": self.sync_state,
            "scope_kind": self.scope_kind,
            "directory_confirmed": self.directory_confirmed,
            "expected_scope_count": self.expected_scope_count,
            "confirmed_scopes": self.confirmed_scopes,
            "unconfirmed_scopes": self.unconfirmed_scopes,
            "item_counts": self.item_counts,
            "anomaly_code": self.anomaly_code,
            "anomaly_message": self.anomaly_message,
            "next_retry_at": self.next_retry_at,
        }


# ---------------------------------------------------------------------------
# Shared HTTP-200 Login HTML & Schema Validation Helpers
# ---------------------------------------------------------------------------

def _as_text(body: str | bytes | None) -> str:
    if body is None:
        return ""
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace")
    return str(body)


def looks_like_html(body: str | bytes | None, *, content_type: str | None = None) -> bool:
    """Return True if an HTTP body appears to be an HTML document."""
    ct = str(content_type or "").lower()
    text = _as_text(body).lstrip("\ufeff")
    if "text/html" in ct or "application/xhtml" in ct:
        return bool(text.strip())
    return bool(_HTML_LEAD_RE.search(text[:2048]))


def looks_like_login_html(
    body: str | bytes | None,
    *,
    content_type: str | None = None,
    allow_prose_hint: bool = False,
) -> bool:
    """Return True if an HTTP body is an HTML login / SSO / auth-gate page.

    Requires structural login signals (password input, login form action, login
    ``<title>``, SSO meta/JS redirect, or explicit SSO login link) so benign
    authenticated HTML mentioning auth topics in assignment text does not
    false-positive. ``allow_prose_hint=True`` is only used after a non-HTML
    contract (JSON/iCal) has already failed parsing and produced an HTML page.
    """
    text = _as_text(body).lstrip("\ufeff")
    if not text.strip():
        return False
    is_html = looks_like_html(text, content_type=content_type) or bool(_HTML_TAG_RE.search(text[:4096]))
    if not is_html:
        return False
    sample = text[:16384]
    if (
        _LOGIN_PASSWORD_INPUT_RE.search(sample)
        or _LOGIN_FORM_ACTION_RE.search(sample)
        or _LOGIN_TITLE_RE.search(sample)
        or _LOGIN_REDIRECT_RE.search(sample)
        or _LOGIN_SSO_HREF_RE.search(sample)
    ):
        return True
    if allow_prose_hint:
        lowered = sample.lower()
        return any(phrase in lowered for phrase in _NON_HTML_ENDPOINT_LOGIN_PHRASES)
    return False


def classify_http_200_anomaly(
    body: str | bytes | None,
    *,
    expected_kind: str = "json",
    content_type: str | None = None,
) -> PayloadAnomaly | None:
    """Validate an HTTP 200 response body against expected payload kind.

    Returns ``None`` when the envelope matches ``expected_kind`` (``json``,
    ``ical``, or ``html``), or a ``PayloadAnomaly`` describing why the response
    must be treated as ``schema_anomaly`` and protect the existing cache.
    """
    if expected_kind not in ("json", "ical", "html"):
        raise ValueError(f"unsupported expected_kind: {expected_kind!r}")

    text = _as_text(body).lstrip("\ufeff")
    stripped = text.strip()

    if expected_kind == "json":
        if not stripped:
            return PayloadAnomaly(
                anomaly_code="empty_json_body",
                message="平台返回空响应，已保留上次数据",
            )
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            if looks_like_login_html(text, content_type=content_type, allow_prose_hint=True):
                return PayloadAnomaly(
                    anomaly_code="http_200_html_login",
                    message="平台返回登录页面而非数据接口，已保留上次数据",
                    is_login_html=True,
                )
            if looks_like_html(text, content_type=content_type):
                return PayloadAnomaly(
                    anomaly_code="http_200_unexpected_html",
                    message="平台返回异常网页而非数据接口，已保留上次数据",
                )
            return PayloadAnomaly(
                anomaly_code="invalid_json_payload",
                message="平台返回非 JSON 数据，已保留上次数据",
                detail=str(exc),
            )
        if not isinstance(parsed, (dict, list)):
            return PayloadAnomaly(
                anomaly_code="unexpected_json_root",
                message="平台数据结构异常，已保留上次数据",
            )
        return None

    if expected_kind == "ical":
        if not stripped:
            return PayloadAnomaly(
                anomaly_code="empty_ical_body",
                message="Canvas 日历馈送返回空内容，已保留上次数据",
            )
        upper = stripped.upper()
        if upper.startswith("BEGIN:VCALENDAR"):
            if upper.rfind("END:VCALENDAR") > 0:
                return None
            return PayloadAnomaly(
                anomaly_code="truncated_ical_feed",
                message="Canvas 日历馈送内容不完整，已保留上次数据",
            )
        if looks_like_login_html(text, content_type=content_type, allow_prose_hint=True):
            return PayloadAnomaly(
                anomaly_code="http_200_html_login",
                message="Canvas 日历馈送返回登录页面，已保留上次数据",
                is_login_html=True,
            )
        if looks_like_html(text, content_type=content_type):
            return PayloadAnomaly(
                anomaly_code="http_200_unexpected_html",
                message="Canvas 日历馈送返回异常网页，已保留上次数据",
            )
        return PayloadAnomaly(
            anomaly_code="invalid_ical_envelope",
            message="Canvas 日历馈送格式异常，已保留上次数据",
        )

    # expected_kind == "html"
    if not stripped:
        return PayloadAnomaly(
            anomaly_code="empty_html_body",
            message="平台页面返回空内容，已保留上次数据",
        )
    if looks_like_login_html(text, content_type=content_type, allow_prose_hint=False):
        return PayloadAnomaly(
            anomaly_code="http_200_html_login",
            message="平台返回登录页面，已保留上次数据",
            is_login_html=True,
        )
    lowered = stripped.lower()
    if "<html" in lowered and "</html>" not in lowered:
        return PayloadAnomaly(
            anomaly_code="truncated_html_document",
            message="平台页面内容不完整，已保留上次数据",
        )
    return None


def validate_non_empty_records_schema(
    records: Any,
    required_field_groups: Iterable[tuple[str, ...]],
    *,
    entity_name: str = "items",
) -> PayloadAnomaly | None:
    """Detect renamed/missing fields on a non-empty record list.

    Each entry in ``required_field_groups`` is a tuple of acceptable key aliases.
    Empty lists return ``None`` (valid empty list). Non-empty lists where any
    row is not a dict, or where zero rows satisfy all required field groups,
    return a ``PayloadAnomaly`` to prevent silent empty wipes.
    """
    if not isinstance(records, list):
        return PayloadAnomaly(
            anomaly_code="schema_invalid_list",
            message=f"平台 {entity_name} 列表结构异常，已保留上次数据",
        )
    if not records:
        return None
    groups = [tuple(g) for g in required_field_groups if g]
    if any(not isinstance(row, dict) for row in records):
        return PayloadAnomaly(
            anomaly_code="schema_invalid_record_type",
            message=f"平台 {entity_name} 记录格式异常，已保留上次数据",
        )
    if not groups:
        return None

    def _row_matches(row: dict[str, Any]) -> bool:
        for aliases in groups:
            if not any(
                key in row and row[key] is not None and str(row[key]).strip() != ""
                for key in aliases
            ):
                return False
        return True

    if not any(_row_matches(row) for row in records):
        expected = ", ".join("/".join(g) for g in groups)
        return PayloadAnomaly(
            anomaly_code="schema_missing_required_fields",
            message=f"平台 {entity_name} 关键字段缺失或已改名，已保留上次数据",
            detail=f"expected fields: {expected}",
        )
    return None


# ---------------------------------------------------------------------------
# Normalization & Formatting Helpers
# ---------------------------------------------------------------------------

def _normalize_scopes(
    raw_scopes: Any,
    *,
    confirmed: bool,
    fallback_reason: str | None = None,
    fallback_error_code: str | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(raw_scopes, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw_scopes:
        if isinstance(entry, SyncScope):
            scope_dict = entry.to_dict()
        elif isinstance(entry, Mapping):
            raw_id = entry.get("id")
            raw_name = entry.get("name") or entry.get("course") or entry.get("title")
            clean_id = str(raw_id if raw_id is not None and str(raw_id).strip() else (raw_name or "")).strip()
            clean_name = str(raw_name if raw_name is not None and str(raw_name).strip() else clean_id).strip()
            if not clean_id:
                continue
            scope_dict = {"id": clean_id, "name": clean_name}
            if not confirmed:
                reason = entry.get("reason") or fallback_reason
                err_code = entry.get("error_code") or fallback_error_code
                if reason:
                    scope_dict["reason"] = str(reason)[:200]
                if err_code:
                    scope_dict["error_code"] = str(err_code)[:80]
        elif entry is not None and str(entry).strip():
            clean_id = str(entry).strip()
            scope_dict = {"id": clean_id, "name": clean_id}
            if not confirmed:
                if fallback_reason:
                    scope_dict["reason"] = str(fallback_reason)[:200]
                if fallback_error_code:
                    scope_dict["error_code"] = str(fallback_error_code)[:80]
        else:
            continue
        dedupe_key = scope_dict["id"]
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        result.append(scope_dict)
    return result


def valid_status_document(raw) -> bool:
    """Validate the storage envelope without normalizing damaged data to unconfigured."""
    if not isinstance(raw, dict):
        return False
    platforms = raw.get("platforms", {})
    return isinstance(platforms, dict) and all(
        isinstance(platforms[name], dict) for name in PLATFORMS if name in platforms
    )


def scopes_complete(expected, confirmed, unconfirmed) -> bool:
    """Old clients may omit coverage. An explicit count requires distinct confirmed IDs."""
    if unconfirmed:
        return False
    if expected is None:
        return True
    return (type(expected) is int and expected >= 0
            and len(_normalize_scopes(confirmed, confirmed=True)) == expected)


def _normalize_item_counts(raw_counts: Any) -> dict[str, int]:
    defaults = {"total": 0, "added": 0, "retained": 0, "preserved_unconfirmed": 0}
    if not isinstance(raw_counts, Mapping):
        return defaults
    result = dict(defaults)
    for key in defaults:
        val = raw_counts.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            result[key] = val
    return result


def _parse_iso_shanghai(raw_ts: Any) -> datetime | None:
    if not raw_ts or not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return to_shanghai(dt)


def format_age_label(age_seconds: int | None) -> str | None:
    """Format an elapsed age in seconds into a concise Chinese duration."""
    if age_seconds is None or age_seconds < 0:
        return None
    if age_seconds < 60:
        return "刚刚"
    if age_seconds < 3600:
        return f"{age_seconds // 60} 分钟"
    if age_seconds < 86400:
        return f"{age_seconds // 3600} 小时"
    return f"{age_seconds // 86400} 天"


def format_empty_todo_copy(has_unconfirmed: bool) -> str:
    """Return the exact empty-todo summary copy required across consumers."""
    return COPY_UNCONFIRMED_EMPTY if has_unconfirmed else COPY_ALL_CLEAR


def _is_schema_error_code(error_code: str | None) -> bool:
    if not error_code or not isinstance(error_code, str):
        return False
    lowered = error_code.strip().lower()
    return lowered == "schema_anomaly" or lowered.startswith(SCHEMA_ERROR_PREFIXES)


def _infer_sync_state(
    *,
    conn: str,
    raw_sync_state: Any,
    raw_data_state: str,
    error_code: str | None,
    anomaly_code: str | None,
    consecutive_failures: int,
    unconfirmed_scope_count: int,
    directory_confirmed: bool | None,
    last_complete_sync_at: str | None,
    connected_at: str | None = None,
) -> str | None:
    if conn == "unconfigured":
        return None
    if conn == "needs_reauth":
        return "auth_expired"
    if conn == "disconnected":
        return raw_sync_state if raw_sync_state in SYNC_STATE_SET else None

    # conn == "connected"
    if directory_confirmed is False and raw_sync_state in COMPLETE_SYNC_STATES:
        return "transient_failure"
    if raw_sync_state in SYNC_STATE_SET and raw_sync_state not in COMPLETE_SYNC_STATES:
        return str(raw_sync_state)
    if anomaly_code or _is_schema_error_code(error_code):
        return "schema_anomaly"
    if error_code in AUTH_ERROR_CODES:
        return "auth_expired"
    if (
        raw_data_state == "partial"
        or error_code in PARTIAL_ERROR_CODES
        or unconfirmed_scope_count > 0
    ):
        return "partial_success"
    if consecutive_failures > 0 or error_code or directory_confirmed is False:
        return "transient_failure"
    if last_complete_sync_at:
        conn_dt = _parse_iso_shanghai(connected_at)
        comp_dt = _parse_iso_shanghai(last_complete_sync_at)
        if raw_sync_state is None and conn_dt is not None and comp_dt is not None and conn_dt > comp_dt:
            # Reconnected after the previous sync; await first post-reconnect complete sync.
            return None
        return raw_sync_state if raw_sync_state in COMPLETE_SYNC_STATES else "complete_success"
    return None


# ---------------------------------------------------------------------------
# Single-Source-of-Truth Evaluators (Pure + Single-Read)
# ---------------------------------------------------------------------------

def evaluate_platform(
    platform: str,
    status: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
    connection_state_override: str | None = None,
    has_cache: bool | None = None,
    refreshing: bool = False,
) -> dict[str, Any]:
    """Evaluate one platform's sync credibility from persisted status metadata.

    Pure function (performs zero disk I/O) compatible with both legacy/R1
    ``platform_sync_status.json`` entries and R3 extended entries.
    """
    if platform not in PLATFORM_LABELS:
        raise ValueError(f"unsupported platform: {platform!r}")

    label = PLATFORM_LABELS[platform]
    now_cst = to_shanghai(now) if now is not None else now_shanghai()
    raw = dict(status) if isinstance(status, Mapping) else {}

    conn = raw.get("connection_state")
    if conn not in CONNECTION_STATES:
        conn = "unconfigured"
    if connection_state_override == "needs_reauth":
        conn = "needs_reauth"
    elif conn == "unconfigured" and connection_state_override in CONNECTION_STATES:
        conn = str(connection_state_override)

    raw_data_state = str(raw.get("data_state") or "unavailable")
    last_complete_sync_at = raw.get("last_complete_sync_at") or raw.get("last_success_at")
    last_success_at = raw.get("last_success_at") or last_complete_sync_at
    last_attempt_at = raw.get("last_attempt_at")

    if has_cache is not None:
        has_cache_effective = bool(has_cache)
    else:
        has_cache_effective = (
            raw_data_state in {"fresh", "partial", "cached", "stale"}
            or bool(last_complete_sync_at)
        )

    raw_failures = raw.get("consecutive_failures")
    consecutive_failures = (
        raw_failures
        if isinstance(raw_failures, int) and not isinstance(raw_failures, bool) and raw_failures >= 0
        else 0
    )
    error_code = str(raw["error_code"]) if raw.get("error_code") else None
    error_message = str(raw["error_message"]) if raw.get("error_message") else None
    anomaly_code = str(raw["anomaly_code"]) if raw.get("anomaly_code") else None
    anomaly_message = str(raw["anomaly_message"]) if raw.get("anomaly_message") else None
    next_retry_at = str(raw["next_retry_at"]) if raw.get("next_retry_at") else None
    calendar_eligible = bool(raw.get("calendar_eligible", False))

    raw_scope_kind = raw.get("scope_kind")
    scope_kind = str(raw_scope_kind) if raw_scope_kind in ("course", "feed") else PLATFORM_SCOPE_KINDS[platform]

    raw_dir_confirmed = raw.get("directory_confirmed")
    directory_confirmed: bool | None = raw_dir_confirmed if isinstance(raw_dir_confirmed, bool) else None

    confirmed_scopes = _normalize_scopes(raw.get("confirmed_scopes"), confirmed=True)
    raw_unconfirmed = raw.get("unconfirmed_scopes")
    if isinstance(raw_unconfirmed, list) and raw_unconfirmed:
        unconfirmed_scopes = _normalize_scopes(
            raw_unconfirmed,
            confirmed=False,
            fallback_reason=error_message,
            fallback_error_code=error_code,
        )
    else:
        unconfirmed_scopes = _normalize_scopes(
            raw.get("failed_courses"),
            confirmed=False,
            fallback_reason=error_message,
            fallback_error_code=error_code,
        )
    failed_courses = [s["name"] or s["id"] for s in unconfirmed_scopes]

    confirmed_scope_count = len(confirmed_scopes)
    unconfirmed_scope_count = len(unconfirmed_scopes)

    raw_expected = raw.get("expected_scope_count")
    if directory_confirmed is False:
        # Course directory fetch failure MUST NEVER misclassify expected courses as 0.
        expected_scope_count: int | None = None
    elif isinstance(raw_expected, int) and not isinstance(raw_expected, bool) and raw_expected >= 0:
        expected_scope_count = raw_expected
    elif confirmed_scope_count or unconfirmed_scope_count:
        expected_scope_count = confirmed_scope_count + unconfirmed_scope_count
    else:
        expected_scope_count = None

    item_counts = _normalize_item_counts(raw.get("item_counts"))

    sync_state = _infer_sync_state(
        conn=conn,
        raw_sync_state=raw.get("sync_state"),
        raw_data_state=raw_data_state,
        error_code=error_code,
        anomaly_code=anomaly_code,
        consecutive_failures=consecutive_failures,
        unconfirmed_scope_count=unconfirmed_scope_count,
        directory_confirmed=directory_confirmed,
        last_complete_sync_at=last_complete_sync_at,
        connected_at=raw.get("connected_at"),
    )

    completed_dt = _parse_iso_shanghai(last_complete_sync_at)
    if conn == "connected" and sync_state in COMPLETE_SYNC_STATES:
        if not scopes_complete(raw_expected, confirmed_scopes, unconfirmed_scopes):
            sync_state = "partial_success"
        elif completed_dt is None or has_cache is False:
            sync_state = "transient_failure"
            error_code = "cache_missing" if has_cache is False else "invalid_sync_time"
            error_message = "本地缓存缺失，请重新同步" if has_cache is False else "完整同步时间无效，请重新同步"
    stale_age_seconds: int | None = None
    if completed_dt is not None:
        stale_age_seconds = max(0, int((now_cst - completed_dt).total_seconds()))
    stale_age_label = format_age_label(stale_age_seconds)

    aging_h, stale_h = PLATFORM_STALE_THRESHOLDS.get(platform, (2, 6))
    is_aging = bool(
        stale_age_seconds is not None
        and stale_age_seconds > aging_h * 3600
        and stale_age_seconds <= stale_h * 3600
    )
    is_stale = bool(
        (stale_age_seconds is not None and stale_age_seconds > stale_h * 3600)
        or (raw_data_state == "stale" and stale_age_seconds is None)
    )

    # Default derived fields
    effective_conn = conn
    data_state = "cached" if has_cache_effective else "unavailable"
    freshness = data_state
    credibility = "unconfigured"
    is_confirmed = False
    is_degraded = False
    reauth_required = False
    severity = "none"
    ui_badge = "未连接"
    ui_summary = ""
    ui_detail = ""

    if conn == "unconfigured":
        data_state = "unavailable"
        freshness = "unavailable"
    elif conn == "needs_reauth" or sync_state == "auth_expired":
        effective_conn = "needs_reauth"
        sync_state = "auth_expired"
        credibility = "auth_expired"
        data_state = "cached" if has_cache_effective else "unavailable"
        freshness = data_state
        is_confirmed = False
        is_degraded = True
        reauth_required = True
        severity = "danger"
        ui_badge = "需重新登录"
        ui_summary = f"{label}需要重新登录"
        ui_detail = error_message or "登录状态已失效，请重新登录以恢复同步"
    elif conn == "disconnected":
        credibility = "disconnected"
        data_state = "cached" if has_cache_effective else "unavailable"
        freshness = data_state
        is_confirmed = False
        is_degraded = True
        severity = "warning"
        ui_badge = "已断开"
        if has_cache_effective and stale_age_label and stale_age_label != "刚刚":
            ui_summary = f"{label}已断开，显示的是 {stale_age_label}前的数据"
        else:
            ui_summary = f"{label}已断开连接"
        ui_detail = "已断开连接，当前仅保留历史缓存" if has_cache_effective else "已断开连接，暂无缓存数据"
    elif sync_state == "schema_anomaly":
        credibility = "schema_anomaly"
        data_state = "cached" if has_cache_effective else "unavailable"
        freshness = data_state
        is_confirmed = False
        is_degraded = True
        severity = "danger"
        ui_badge = "数据异常"
        ui_summary = (
            f"{label}数据格式异常，已保留上次数据"
            if has_cache_effective
            else f"{label}数据格式异常，暂无法读取"
        )
        ui_detail = anomaly_message or error_message or "平台返回结构与预期不符，已保护原有缓存"
    elif sync_state == "partial_success":
        credibility = "partial"
        data_state = "partial" if has_cache_effective else "unavailable"
        freshness = "partial" if has_cache_effective else "unavailable"
        is_confirmed = False
        is_degraded = True
        severity = "warning"
        ui_badge = "部分未确认"
        if scope_kind == "course" and unconfirmed_scope_count > 0:
            ui_summary = f"{label}有 {unconfirmed_scope_count} 门课程尚未确认"
        elif directory_confirmed is False:
            ui_summary = f"{label}课程目录尚未确认"
        else:
            ui_summary = f"{label}部分内容尚未确认"
        if unconfirmed_scopes:
            parts = [
                f"{s['name']}：{s['reason']}" if s.get("reason") else s["name"]
                for s in unconfirmed_scopes[:5]
            ]
            if len(unconfirmed_scopes) > 5:
                parts.append(f"等 {len(unconfirmed_scopes)} 项")
            ui_detail = "；".join(parts)
        else:
            ui_detail = error_message or "未确认课程已保留上次可信缓存"
    elif sync_state == "transient_failure":
        credibility = "transient_error"
        if has_cache_effective and is_stale:
            data_state = "stale"
            freshness = "stale"
        else:
            data_state = "cached" if has_cache_effective else "unavailable"
            freshness = data_state
        is_confirmed = False
        is_degraded = True
        severity = "warning"
        ui_badge = "同步失败"
        if has_cache_effective and stale_age_seconds is not None and stale_age_seconds >= 3600 and stale_age_label:
            ui_summary = f"{label}显示的是 {stale_age_label}前的数据"
        elif directory_confirmed is False:
            ui_summary = (
                f"{label}课程目录暂时无法获取，已保留上次数据"
                if has_cache_effective
                else f"{label}课程目录暂时无法获取"
            )
        else:
            ui_summary = f"{label}同步失败，已保留上次数据" if has_cache_effective else f"{label}同步失败"
        ui_detail = error_message or "平台暂时无法访问，将稍后自动重试"
    elif sync_state in COMPLETE_SYNC_STATES:
        if is_stale:
            credibility = "stale"
            data_state = "stale"
            freshness = "stale"
            is_confirmed = False
            is_degraded = True
            severity = "warning"
            ui_badge = "数据较旧"
            if stale_age_label and stale_age_label != "刚刚":
                ui_summary = f"{label}显示的是 {stale_age_label}前的数据"
                ui_detail = f"上次完整同步于 {stale_age_label}前，建议重新同步"
            else:
                ui_summary = f"{label}数据较旧，建议重新同步"
                ui_detail = "上次完整同步时间过久，建议重新同步"
        else:
            credibility = "confirmed_empty" if sync_state == "complete_empty" else "confirmed"
            data_state = "fresh"
            freshness = "aging" if is_aging else "fresh"
            is_confirmed = True
            is_degraded = False
            severity = "none"
            ui_badge = "已连接"
            ui_summary = ""
            ui_detail = "已确认当前暂无待办" if sync_state == "complete_empty" else "已完整同步"
    else:
        # Connected but never completed a sync yet
        credibility = "unconfirmed"
        data_state = "cached" if has_cache_effective else "unavailable"
        freshness = data_state
        is_confirmed = False
        is_degraded = True
        severity = "info" if refreshing else "warning"
        ui_badge = "同步中…" if refreshing else "待同步"
        ui_summary = f"{label}正在首次同步" if refreshing else f"{label}尚未完成同步"
        ui_detail = "正在进行首次完整同步" if refreshing else "已连接，尚未完成首次完整同步"

    if refreshing and credibility not in ("auth_expired", "disconnected", "unconfigured"):
        ui_badge = "同步中…"

    return {
        # Backward-compatible keys
        "platform": platform,
        "label": label,
        "connection_state": effective_conn,
        "data_state": data_state,
        "last_attempt_at": last_attempt_at,
        "last_success_at": last_success_at,
        "last_complete_sync_at": last_complete_sync_at,
        "consecutive_failures": consecutive_failures,
        "error_code": error_code,
        "error_message": error_message,
        "failed_courses": failed_courses,
        "refreshing": bool(refreshing),
        # Unified R3/R4 credibility contract
        "sync_state": sync_state,
        "freshness": freshness,
        "credibility": credibility,
        "is_confirmed": is_confirmed,
        "is_degraded": is_degraded,
        "is_stale": is_stale,
        "reauth_required": reauth_required,
        "stale_age_seconds": stale_age_seconds,
        "stale_age_label": stale_age_label,
        "calendar_eligible": calendar_eligible,
        "scope_kind": scope_kind,
        "directory_confirmed": directory_confirmed,
        "expected_scope_count": expected_scope_count,
        "confirmed_scope_count": confirmed_scope_count,
        "unconfirmed_scope_count": unconfirmed_scope_count,
        "confirmed_scopes": confirmed_scopes,
        "unconfirmed_scopes": unconfirmed_scopes,
        "item_counts": item_counts,
        "anomaly_code": anomaly_code,
        "anomaly_message": anomaly_message,
        "next_retry_at": next_retry_at,
        # Consumer-ready concise presentation
        "severity": severity,
        "ui_badge": ui_badge,
        "ui_summary": ui_summary,
        "ui_detail": ui_detail,
    }


def evaluate_all(
    sync_platforms: Mapping[str, Mapping[str, Any]] | None,
    *,
    now: datetime | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate all 6 platforms in one pure pass (zero disk I/O)."""
    now_cst = to_shanghai(now) if now is not None else now_shanghai()
    source_map = sync_platforms if isinstance(sync_platforms, Mapping) else {}
    override_map = overrides if isinstance(overrides, Mapping) else {}

    evaluated: dict[str, dict[str, Any]] = {}
    for platform in PLATFORMS:
        ov = override_map.get(platform)
        ov_dict = ov if isinstance(ov, Mapping) else {}
        evaluated[platform] = evaluate_platform(
            platform,
            source_map.get(platform),
            now=now_cst,
            connection_state_override=ov_dict.get("connection_state"),
            has_cache=ov_dict.get("has_cache"),
            refreshing=bool(ov_dict.get("refreshing", False)),
        )

    configured_sources = [p for p in PLATFORMS if evaluated[p]["connection_state"] != "unconfigured"]
    confirmed_sources = [p for p in configured_sources if evaluated[p]["is_confirmed"]]
    unconfirmed_sources = [p for p in configured_sources if not evaluated[p]["is_confirmed"]]
    degraded_sources = [p for p in configured_sources if evaluated[p]["is_degraded"]]
    reauth_platforms = [p for p in PLATFORMS if evaluated[p]["reauth_required"]]

    issues: list[dict[str, Any]] = []
    for platform in unconfirmed_sources:
        ev = evaluated[platform]
        if not ev["ui_summary"]:
            continue
        issues.append({
            "platform": platform,
            "label": ev["label"],
            "sync_state": ev["sync_state"],
            "credibility": ev["credibility"],
            "severity": ev["severity"],
            "message": ev["ui_summary"],
            "detail": ev["ui_detail"],
            "unconfirmed_scope_count": ev["unconfirmed_scope_count"],
        })

    order_index = {p: idx for idx, p in enumerate(PLATFORMS)}
    issues.sort(key=lambda item: (CREDIBILITY_PRIORITY.get(item["credibility"], 50), order_index[item["platform"]]))

    has_unconfirmed = bool(unconfirmed_sources)
    return {
        "evaluated_at": now_cst.isoformat(),
        "platforms": evaluated,
        "configured_sources": configured_sources,
        "confirmed_sources": confirmed_sources,
        "unconfirmed_sources": unconfirmed_sources,
        "degraded_sources": degraded_sources,
        "reauth_platforms": reauth_platforms,
        "all_confirmed": not has_unconfirmed,
        "has_unconfirmed": has_unconfirmed,
        "primary_issue": issues[0] if issues else None,
        "issues": issues,
        "empty_todo_copy": format_empty_todo_copy(has_unconfirmed),
    }


def _cache_overrides(username, statuses, overrides):
    """Agent and calendar must distinguish a missing cache from a verified empty list."""
    import platform_sync

    result = dict(overrides or {})
    directory = platform_sync._path(username).parent
    for platform, status in statuses.items():
        if platform not in PLATFORMS or status.get("connection_state") != "connected":
            continue
        if not status.get("last_complete_sync_at"):
            continue
        current = result.get(platform) or {}
        if "has_cache" not in current:
            result[platform] = {**current, "has_cache": (directory / f"{platform}_cache.json").is_file()}
    return result


def evaluate_user(
    username: str,
    *,
    now: datetime | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Load ``platform_sync_status.json`` once and evaluate all 6 platforms."""
    import platform_sync

    loaded = platform_sync.load(username)
    statuses = loaded["platforms"]
    return evaluate_all(statuses, now=now, overrides=_cache_overrides(username, statuses, overrides))


def calendar_eligibility_report(
    username_or_platforms: str | Mapping[str, Mapping[str, Any]],
    *,
    now: datetime | None = None,
    legacy_default: bool = False,
    recorded_platforms: Iterable[str] | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute Calendar export eligibility and credibility in one pass.

    Preserves the existing contract: ``legacy_default=True`` applies ONLY to
    platforms that have no recorded entry in ``platform_sync_status.json``.
    """
    if isinstance(username_or_platforms, str):
        import platform_sync
        raw_platforms = platform_sync.read_platforms(platform_sync._path(username_or_platforms))
        recorded = set(raw_platforms.keys())
        normalized = {
            platform: platform_sync._normalize_platform(raw_platforms.get(platform), platform=platform)
            for platform in PLATFORMS
        }
        overrides = _cache_overrides(username_or_platforms, normalized, overrides)
    else:
        normalized = dict(username_or_platforms)
        recorded = set(recorded_platforms) if recorded_platforms is not None else set(normalized.keys())

    evaluation = evaluate_all(normalized, now=now, overrides=overrides)
    eligible_sources: list[str] = []
    ineligible_sources: list[str] = []
    unconfirmed_eligible_sources: list[str] = []

    for platform in PLATFORMS:
        ev = evaluation["platforms"][platform]
        is_eligible = ev["calendar_eligible"] if platform in recorded else bool(legacy_default)
        if is_eligible:
            eligible_sources.append(platform)
            if ev["connection_state"] != "unconfigured" and not ev["is_confirmed"]:
                unconfirmed_eligible_sources.append(platform)
        elif ev["connection_state"] != "unconfigured":
            ineligible_sources.append(platform)

    return {
        "eligible_sources": eligible_sources,
        "ineligible_sources": ineligible_sources,
        "unconfirmed_eligible_sources": unconfirmed_eligible_sources,
        "evaluation": evaluation,
    }


__all__ = [
    "AUTH_ERROR_CODES",
    "COMPLETE_SYNC_STATES",
    "CONNECTION_STATES",
    "COPY_ALL_CLEAR",
    "COPY_UNCONFIRMED_EMPTY",
    "CREDIBILITY_PRIORITY",
    "PARTIAL_ERROR_CODES",
    "PLATFORMS",
    "PLATFORM_LABELS",
    "PLATFORM_SCOPE_KINDS",
    "PLATFORM_STALE_THRESHOLDS",
    "PayloadAnomaly",
    "SCHEMA_ERROR_PREFIXES",
    "SYNC_STATES",
    "SYNC_STATE_SET",
    "SyncOutcome",
    "SyncScope",
    "calendar_eligibility_report",
    "classify_http_200_anomaly",
    "evaluate_all",
    "evaluate_platform",
    "evaluate_user",
    "format_age_label",
    "format_empty_todo_copy",
    "looks_like_html",
    "looks_like_login_html",
    "validate_non_empty_records_schema",
]
