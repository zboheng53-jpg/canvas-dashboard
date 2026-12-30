"""Read-only 6-platform reconciliation and cache-check CLI (R5 Part B).

Compares live upstream platform data (or local cached state in ``--mode cache-check``)
against system caches across 4 dimensions:
  1. Count (reporting ``retained_after_upstream_drop=True`` distinctly from unexpected extras)
  2. Identity (canonical normalized item IDs, including Canvas migration aliases)
  3. Due time (normalized via ``time_semantics.parse_due`` in Asia/Shanghai)
  4. Submission status (``remote_status`` via ``task_state.normalize_remote_status``;
     explicitly asserts ``remote_status == "unknown"`` for Tongji OJ)

STRICT READ-ONLY & SAFETY GUARANTEES:
- Never writes, creates, locks, or deletes any file in ``data_dir`` (does not import
  ``storage``, ``auth``, ``user_paths``, ``db``, or mutating client/store modules).
- Never triggers WAL recovery, token/cookie renewal writes, cache updates, or Chromium launches.
- Never prints or logs secrets (passwords, tokens, cookies, Canvas feed URLs).
- Tongji OJ strictly allows ONLY ``GET /index.php/assignments`` (enforced by URL guard);
  never opens problem detail pages or submits anything.

Usage:
    python scripts/reconcile_platforms_readonly.py --data-dir data --user alice --mode cache-check --json
    python scripts/reconcile_platforms_readonly.py --data-dir data --user alice --platforms canvas,haoke --mode live
"""
from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import requests
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import settings
import sync_credibility
from task_state import REMOTE_STATUSES, normalize_remote_status
from time_semantics import SHANGHAI_TZ, now_shanghai, parse_due

CST = SHANGHAI_TZ
PLATFORMS: tuple[str, ...] = sync_credibility.PLATFORMS
PLATFORM_LABELS: dict[str, str] = dict(sync_credibility.PLATFORM_LABELS)
RETENTION_DAYS = 30

TONGJIOJ_BASE_URL = "https://oj.tongji.edu.cn"
TONGJIOJ_ASSIGNMENTS_URL = f"{TONGJIOJ_BASE_URL}/index.php/assignments"
TONGJIOJ_ALLOWED_PATH = "/index.php/assignments"

ZHIHUISHU_SMART_COURSE_HOST = "ai-smart-course-student-pro.zhihuishu.com"
ZHIHUISHU_TASK_LIST_API_URL = "https://kg-run-student.zhihuishu.com/student/gateway/t/task/taskList"

HAOKE_PAGE_SIZE = 200
HAOKE_MAX_PAGES = 10
ZXM_MAX_PAGES = 10
KTP_PAGE_LIMIT = 50
KTP_MAX_PAGES = 10
ZHS_MAX_PAGES = 10

CACHE_FILENAMES: dict[str, str] = {
    "canvas": "canvas_cache.json",
    "haoke": "haoke_cache.json",
    "zhixuemeng": "zhixuemeng_cache.json",
    "zhihuishu": "zhihuishu_cache.json",
    "ketangpai": "ketangpai_cache.json",
    "tongjioj": "tongjioj_cache.json",
}

STATE_FILENAMES: dict[str, str] = {
    "canvas": "canvas_state.json",
    "haoke": "haoke_state.json",
    "zhixuemeng": "zhixuemeng_state.json",
    "zhihuishu": "zhihuishu_state.json",
    "ketangpai": "ketangpai_state.json",
    "tongjioj": "tongjioj_state.json",
}

_HAOKE_AUTH_CODES = {401, 403, 10001, 10002, 20001, 20002, 40001, "401", "403", "10001", "10002"}
_HAOKE_AUTH_KEYWORDS = ("token", "登录", "过期", "失效", "未授权", "unauthorized", "expired", "认证失败")
_ZXM_AUTH_CODES = {401, 403, "401", "403"}
_ZXM_AUTH_KEYWORDS = ("token", "失效", "过期", "登录", "未授权", "unauthorized", "expired")
_KTP_AUTH_CODES = {401, 403, 10001, 10002, 20001, 20002, 30001, 30002, 40001, "401", "403", "10001", "10002"}
_KTP_AUTH_KEYWORDS = ("token", "登录", "过期", "失效", "未授权", "重新登录", "unauthorized", "expired")
_ZHS_AUTH_CODES = {401, 403, 10001, 10002, 20001, 20002, 40001, "401", "403", "10001", "10002"}
_ZHS_AUTH_KEYWORDS = ("登录", "过期", "失效", "未授权", "风控", "验证", "token", "unauthorized", "expired", "login")
_ZHS_TASK_ID_FIELDS = ("id", "workId", "homeworkId", "taskId", "url", "title", "name", "workName", "taskName")
_ZHS_TASK_TITLE_FIELDS = ("title", "name", "workName", "taskName")

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TongjiOJBoundaryError(RuntimeError):
    """Raised when any non-list URL is attempted against Tongji OJ."""


@dataclass
class UpstreamFetchResult:
    """Normalized result of a strictly read-only upstream fetch."""

    ok: bool
    status: str  # "ok" | "missing_credentials" | "auth_expired" | "network_unavailable" | "schema_anomaly" | "incomplete_upstream"
    items: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""
    confirmed_scopes: int = 0
    unconfirmed_scopes: int = 0
    unconfirmed_scope_names: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Strict Read-Only Filesystem & Decryption Helpers (ZERO WRITES)
# ---------------------------------------------------------------------------

def _read_json_readonly(path: Path) -> tuple[Any, str | None]:
    """Read and parse a JSON file without locking, creating, or modifying anything."""
    if not path.is_file():
        return None, "missing"
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None, "corrupt_json"
    except OSError as exc:
        return None, f"read_error:{type(exc).__name__}"
    try:
        return json.loads(raw), None
    except json.JSONDecodeError:
        return None, "corrupt_json"


def _load_master_key_readonly(data_dir: Path) -> bytes | None:
    """Load ``<data_dir>/.encryption_key`` read-only; NEVER create a key file."""
    key_file = data_dir / ".encryption_key"
    if not key_file.is_file():
        return None
    try:
        raw = key_file.read_bytes().strip()
        return raw or None
    except OSError:
        return None


def _resolve_account_id_readonly(data_dir: Path, username: str) -> str | None:
    users, err = _read_json_readonly(data_dir / "users.json")
    if err or not isinstance(users, dict):
        return None
    entry = users.get(username)
    if isinstance(entry, dict) and entry.get("account_id"):
        return str(entry["account_id"])
    return None


def _derive_hkdf_fernet_key(master_key: bytes, account_id: str, platform: str) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=str(account_id).encode("utf-8"),
        info=f"cred:{platform}".encode("utf-8"),
    )
    return base64.urlsafe_b64encode(hkdf.derive(master_key))


def _decrypt_secret_readonly(
    ciphertext: str | None,
    *,
    master_key: bytes | None,
    account_id: str | None = None,
    platform: str | None = None,
) -> str | None:
    """Decrypt legacy global Fernet or HKDF v2 ciphertext in memory only."""
    if not ciphertext or not isinstance(ciphertext, str) or master_key is None:
        return None
    try:
        if ciphertext.startswith("v2:"):
            if not account_id or not platform:
                return None
            derived = _derive_hkdf_fernet_key(master_key, account_id, platform)
            return Fernet(derived).decrypt(ciphertext[3:].encode("ascii")).decode("utf-8")
        raw_token = ciphertext.encode("ascii")
        if account_id and platform:
            try:
                derived = _derive_hkdf_fernet_key(master_key, account_id, platform)
                return Fernet(derived).decrypt(raw_token).decode("utf-8")
            except (InvalidToken, ValueError):
                pass
        return Fernet(master_key).decrypt(raw_token).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return None


def _response_content_type(resp: Any) -> str | None:
    headers = getattr(resp, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    ct = headers.get("Content-Type") or headers.get("content-type")
    return ct if isinstance(ct, str) else None


def _parse_json_http_response(resp: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate an HTTP 200 JSON body via sync_credibility without throwing secrets."""
    raw_text = getattr(resp, "text", None)
    raw_content = getattr(resp, "content", None)
    content_type = _response_content_type(resp)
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
            return None, anomaly.anomaly_code
        decoded = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
        parsed = json.loads(decoded.lstrip("\ufeff"))
    else:
        try:
            parsed = resp.json()
        except Exception:
            return None, "invalid_json_payload"
    if not isinstance(parsed, dict):
        return None, "unexpected_json_root"
    return parsed, None


# ---------------------------------------------------------------------------
# Strict Tongji OJ Read-Only URL Guard
# ---------------------------------------------------------------------------

def assert_tongji_oj_readonly_url(url: str) -> str:
    """Enforce that Tongji OJ read-only requests NEVER leave ``/index.php/assignments``."""
    if not isinstance(url, str) or not url.strip():
        raise TongjiOJBoundaryError("Tongji OJ URL must be a non-empty string")
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise TongjiOJBoundaryError("Tongji OJ URL must be an absolute http/https URL")
    normalized_path = parsed.path.rstrip("/")
    if normalized_path != TONGJIOJ_ALLOWED_PATH:
        raise TongjiOJBoundaryError(
            f"Tongji OJ read-only boundary violation: only {TONGJIOJ_ALLOWED_PATH} is allowed, got {parsed.path!r}"
        )
    if parsed.query or parsed.fragment:
        raise TongjiOJBoundaryError(
            "Tongji OJ read-only boundary violation: query/fragment parameters are forbidden"
        )
    return url.strip()


# ---------------------------------------------------------------------------
# System Cache & Credential Presence Loaders (Read-Only)
# ---------------------------------------------------------------------------

def _load_canvas_aliases(u_dir: Path) -> dict[str, str]:
    data, err = _read_json_readonly(u_dir / "canvas_id_migration.json")
    if err or not isinstance(data, dict):
        return {}
    aliases = data.get("aliases")
    if not isinstance(aliases, dict):
        return {}
    return {str(k): str(v) for k, v in aliases.items()}


def normalize_item_id(platform: str, raw_id: Any, *, canvas_aliases: Mapping[str, str] | None = None) -> str:
    """Canonicalize an item ID for cross-source identity comparison."""
    text = "" if raw_id is None else str(raw_id).strip()
    if platform == "canvas" and canvas_aliases:
        seen: set[str] = set()
        while text in canvas_aliases and text not in seen:
            seen.add(text)
            text = str(canvas_aliases[text]).strip()
    return text


def load_system_cache_readonly(u_dir: Path, platform: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Load cached platform items directly from disk without locks or writes."""
    cache_path = u_dir / CACHE_FILENAMES[platform]
    raw, err = _read_json_readonly(cache_path)
    if err is not None:
        return None, err
    if isinstance(raw, list):
        items = [item for item in raw if isinstance(item, dict)]
        if len(items) != len(raw):
            return None, "invalid_cache_element"
        return items, None
    if isinstance(raw, dict):
        rows = raw.get("items")
        if isinstance(rows, list):
            items = [item for item in rows if isinstance(item, dict)]
            if len(items) != len(rows):
                return None, "invalid_cache_element"
            return items, None
        return None, "missing_items_list"
    return None, "invalid_cache_root"


def inspect_credentials_readonly(
    u_dir: Path,
    platform: str,
    *,
    config: Mapping[str, Any],
    master_key: bytes | None,
    account_id: str | None,
) -> dict[str, Any]:
    """Return strictly non-secret readiness flags for a platform."""
    if platform == "canvas":
        has_url = bool(isinstance(config.get("calendar_feed_url"), str) and config.get("calendar_feed_url", "").strip())
        return {
            "credentials_present": has_url,
            "live_readonly_ready": has_url,
            "credential_source": "calendar_feed_url" if has_url else None,
        }
    if platform == "haoke":
        has_user = bool(config.get("haoke_username"))
        has_enc = bool(config.get("haoke_password_encrypted"))
        decryptable = bool(
            has_user
            and has_enc
            and _decrypt_secret_readonly(
                config.get("haoke_password_encrypted"),
                master_key=master_key,
                account_id=account_id,
                platform="haoke",
            )
        )
        return {
            "credentials_present": has_user and has_enc,
            "live_readonly_ready": decryptable,
            "credential_source": "config_encrypted_password" if (has_user and has_enc) else None,
        }
    if platform == "zhixuemeng":
        has_tok = bool(config.get("zhixuemeng_token_encrypted"))
        has_pwd = bool(config.get("zhixuemeng_credentials_encrypted"))
        decryptable = bool(
            has_tok
            and _decrypt_secret_readonly(
                config.get("zhixuemeng_token_encrypted"),
                master_key=master_key,
                account_id=account_id,
                platform="zhixuemeng",
            )
        )
        return {
            "credentials_present": has_tok or has_pwd,
            "live_readonly_ready": decryptable,
            "credential_source": "config_encrypted_token" if has_tok else ("saved_password_only" if has_pwd else None),
        }
    if platform == "ketangpai":
        has_tok = bool(config.get("ketangpai_token_encrypted"))
        has_pwd = bool(config.get("ketangpai_credentials_encrypted"))
        decryptable = bool(
            has_tok
            and _decrypt_secret_readonly(
                config.get("ketangpai_token_encrypted"),
                master_key=master_key,
                account_id=account_id,
                platform="ketangpai",
            )
        )
        return {
            "credentials_present": has_tok or has_pwd,
            "live_readonly_ready": decryptable,
            "credential_source": "config_encrypted_token" if has_tok else ("saved_password_only" if has_pwd else None),
        }
    if platform == "zhihuishu":
        api_meta, api_err = _read_json_readonly(u_dir / "zhihuishu_api_meta.json")
        cookies_legacy, cookies_err = _read_json_readonly(u_dir / "zhihuishu_cookies.json")
        has_api_meta = (
            api_err is None
            and isinstance(api_meta, dict)
            and bool(api_meta.get("cookies_encrypted"))
            and isinstance(api_meta.get("course_meta"), list)
            and len(api_meta["course_meta"]) > 0
        )
        decryptable = bool(
            has_api_meta
            and _decrypt_secret_readonly(
                api_meta.get("cookies_encrypted"),
                master_key=master_key,
                account_id=account_id,
                platform="zhihuishu",
            )
        )
        has_legacy_cookies = cookies_err is None and bool(cookies_legacy)
        has_legacy_meta = (
            isinstance(cookies_legacy, dict)
            and bool(cookies_legacy.get("cookies"))
            and isinstance(cookies_legacy.get("course_meta"), list)
            and len(cookies_legacy["course_meta"]) > 0
        )
        return {
            "credentials_present": has_api_meta or has_legacy_cookies,
            "live_readonly_ready": decryptable or has_legacy_meta,
            "credential_source": (
                "zhihuishu_api_meta"
                if has_api_meta
                else ("zhihuishu_cookies_with_meta" if has_legacy_meta else ("zhihuishu_cookies_only" if has_legacy_cookies else None))
            ),
        }
    if platform == "tongjioj":
        has_cookies = bool(config.get("tongjioj_cookies_encrypted"))
        has_creds = bool(config.get("tongjioj_credentials_encrypted"))
        decryptable = bool(
            has_cookies
            and _decrypt_secret_readonly(
                config.get("tongjioj_cookies_encrypted"),
                master_key=master_key,
                account_id=account_id,
                platform="tongjioj",
            )
        )
        return {
            "credentials_present": has_cookies or has_creds,
            "live_readonly_ready": decryptable,
            "credential_source": "config_encrypted_cookies" if has_cookies else ("saved_credentials_only" if has_creds else None),
        }
    return {"credentials_present": False, "live_readonly_ready": False, "credential_source": None}


# ---------------------------------------------------------------------------
# 4-Dimension Reconciliation Engine
# ---------------------------------------------------------------------------

def _normalize_due_for_compare(item: Mapping[str, Any]) -> dict[str, Any]:
    raw_due = item.get("due_ts")
    if raw_due in (None, ""):
        raw_due = item.get("due_date")
    kind_hint = "date_only" if item.get("due_date_only") is True else None
    spec = parse_due(raw_due, kind_hint=kind_hint)
    effective_iso = None
    if spec.effective_dt is not None:
        effective_iso = spec.effective_dt.astimezone(CST).replace(microsecond=0).isoformat()
    due_day_iso = spec.due_day.isoformat() if spec.due_day is not None else None
    return {
        "kind": spec.kind,
        "due_day": due_day_iso,
        "effective_at": effective_iso,
        "raw": "" if raw_due is None else str(raw_due),
    }


def _due_matches(upstream_due: Mapping[str, Any], system_due: Mapping[str, Any]) -> bool:
    if upstream_due["kind"] != system_due["kind"]:
        return False
    if upstream_due["kind"] == "none":
        return True
    if upstream_due["kind"] == "date_only":
        return upstream_due["due_day"] == system_due["due_day"]
    return upstream_due["effective_at"] == system_due["effective_at"]


def _compact_item_summary(item_id: str, item: Mapping[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "id": item_id,
        "title": str(item.get("title") or ""),
        "course": str(item.get("course") or ""),
        "due_ts": item.get("due_ts"),
        "remote_status": normalize_remote_status(item.get("remote_status")),
    }
    if item.get("retained_after_upstream_drop"):
        summary["retained_after_upstream_drop"] = True
        if item.get("missing_streak") is not None:
            summary["missing_streak"] = int(item.get("missing_streak") or 0)
    return summary


def reconcile_items(
    platform: str,
    upstream_items: list[dict[str, Any]],
    system_items: list[dict[str, Any]],
    *,
    canvas_aliases: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compare upstream items vs system cache items across Count, Identity, Due, and Status."""
    upstream_by_id: dict[str, dict[str, Any]] = {}
    upstream_duplicates: list[str] = []
    upstream_missing_id = 0
    for item in upstream_items or ():
        if not isinstance(item, dict):
            continue
        cid = normalize_item_id(platform, item.get("id"), canvas_aliases=canvas_aliases)
        if not cid:
            upstream_missing_id += 1
            continue
        if cid in upstream_by_id:
            upstream_duplicates.append(cid)
        else:
            upstream_by_id[cid] = item

    system_by_id: dict[str, dict[str, Any]] = {}
    system_duplicates: list[str] = []
    system_missing_id = 0
    for item in system_items or ():
        if not isinstance(item, dict):
            continue
        cid = normalize_item_id(platform, item.get("id"), canvas_aliases=canvas_aliases)
        if not cid:
            system_missing_id += 1
            continue
        if cid in system_by_id:
            system_duplicates.append(cid)
        else:
            system_by_id[cid] = item

    upstream_ids = set(upstream_by_id)
    system_ids = set(system_by_id)
    matched_ids = sorted(upstream_ids & system_ids)

    missing_in_system = [
        _compact_item_summary(cid, upstream_by_id[cid])
        for cid in sorted(upstream_ids - system_ids)
    ]

    retained_in_system: list[dict[str, Any]] = []
    extra_in_system: list[dict[str, Any]] = []
    for cid in sorted(system_ids - upstream_ids):
        sys_item = system_by_id[cid]
        if bool(sys_item.get("retained_after_upstream_drop")):
            retained_in_system.append(_compact_item_summary(cid, sys_item))
        else:
            extra_in_system.append(_compact_item_summary(cid, sys_item))

    due_mismatches: list[dict[str, Any]] = []
    status_mismatches: list[dict[str, Any]] = []
    policy_violations: list[dict[str, Any]] = []

    for cid in matched_ids:
        up = upstream_by_id[cid]
        sy = system_by_id[cid]
        up_due = _normalize_due_for_compare(up)
        sy_due = _normalize_due_for_compare(sy)
        if not _due_matches(up_due, sy_due):
            due_mismatches.append({
                "id": cid,
                "title": str(up.get("title") or sy.get("title") or ""),
                "upstream_due": up_due["effective_at"] if up_due["kind"] == "exact_dt" else up_due["due_day"],
                "system_due": sy_due["effective_at"] if sy_due["kind"] == "exact_dt" else sy_due["due_day"],
                "upstream_kind": up_due["kind"],
                "system_kind": sy_due["kind"],
            })

        up_status = normalize_remote_status(up.get("remote_status"))
        sy_status = normalize_remote_status(sy.get("remote_status"))
        if up_status != sy_status:
            status_mismatches.append({
                "id": cid,
                "title": str(up.get("title") or sy.get("title") or ""),
                "upstream_status": up_status,
                "system_status": sy_status,
            })

    if platform == "tongjioj":
        for side, mapping in (("upstream", upstream_by_id), ("system", system_by_id)):
            for cid, item in sorted(mapping.items()):
                r_status = normalize_remote_status(item.get("remote_status"))
                if r_status != "unknown":
                    policy_violations.append({
                        "code": "tongjioj_remote_status_must_be_unknown",
                        "side": side,
                        "id": cid,
                        "remote_status": r_status,
                    })

    counts = {
        "upstream": len(upstream_by_id),
        "system_total": len(system_by_id),
        "system_active": len(system_by_id) - len(retained_in_system),
        "system_retained": len(retained_in_system),
        "matched": len(matched_ids),
        "missing_in_system": len(missing_in_system),
        "extra_in_system": len(extra_in_system),
        "due_mismatches": len(due_mismatches),
        "status_mismatches": len(status_mismatches),
        "upstream_duplicates": len(upstream_duplicates),
        "system_duplicates": len(system_duplicates),
        "upstream_missing_id": upstream_missing_id,
        "system_missing_id": system_missing_id,
        "policy_violations": len(policy_violations),
    }

    is_consistent = (
        not missing_in_system
        and not extra_in_system
        and not due_mismatches
        and not status_mismatches
        and not upstream_duplicates
        and not system_duplicates
        and upstream_missing_id == 0
        and system_missing_id == 0
        and not policy_violations
    )

    return {
        "is_consistent": is_consistent,
        "counts": counts,
        "missing_in_system": missing_in_system,
        "extra_in_system": extra_in_system,
        "retained_in_system": retained_in_system,
        "due_mismatches": due_mismatches,
        "status_mismatches": status_mismatches,
        "upstream_duplicates": sorted(set(upstream_duplicates)),
        "system_duplicates": sorted(set(system_duplicates)),
        "policy_violations": policy_violations,
    }


# ---------------------------------------------------------------------------
# Pure Read-Only Upstream Fetchers for All 6 Platforms
# ---------------------------------------------------------------------------

def _canvas_extract_stable_id(url: str, uid: str) -> str:
    if url:
        if "#" in url:
            fragment = url.rsplit("#", 1)[1]
            for prefix, type_name in (("assignment_", "assignment"), ("calendar_event_", "calendar_event")):
                if fragment.startswith(prefix):
                    obj_id = fragment[len(prefix):]
                    if obj_id.isdigit():
                        return f"canvas:{type_name}:{obj_id}"
        for pattern, type_name in (("/assignments/", "assignment"), ("/calendar_events/", "calendar_event")):
            if pattern in url:
                part = url.split(pattern, 1)[1].split("?")[0].split("#")[0].strip("/")
                if part and part.isdigit():
                    return f"canvas:{type_name}:{part}"
    uid_hash = hashlib.sha256((uid or "").encode("utf-8")).hexdigest()
    return f"canvas:event:{uid_hash}"


def fetch_canvas_readonly(
    u_dir: Path,
    *,
    config: Mapping[str, Any],
    master_key: bytes | None,
    account_id: str | None,
    timeout: float,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> UpstreamFetchResult:
    from icalendar import Calendar

    feed_url = config.get("calendar_feed_url")
    if not isinstance(feed_url, str) or not feed_url.strip():
        return UpstreamFetchResult(False, "missing_credentials", message="Canvas 日历链接未配置")

    owns = session is None
    sess = session or requests.Session()
    try:
        resp = sess.get(feed_url.strip(), timeout=timeout, allow_redirects=False)
    except requests.RequestException as exc:
        return UpstreamFetchResult(False, "network_unavailable", message=f"Canvas 网络请求失败: {type(exc).__name__}")
    finally:
        if owns:
            sess.close()

    status_code = getattr(resp, "status_code", 200)
    if status_code in (401, 403):
        return UpstreamFetchResult(False, "auth_expired", message=f"Canvas 日历链接鉴权失败 (HTTP {status_code})")
    if status_code != 200:
        return UpstreamFetchResult(False, "network_unavailable", message=f"Canvas 日历请求返回 HTTP {status_code}")

    raw_text = getattr(resp, "text", "")
    anomaly = sync_credibility.classify_http_200_anomaly(
        raw_text,
        expected_kind="ical",
        content_type=_response_content_type(resp),
    )
    if anomaly is not None:
        return UpstreamFetchResult(False, "schema_anomaly", message=anomaly.message)

    try:
        cal = Calendar.from_ical(raw_text)
    except Exception:
        return UpstreamFetchResult(False, "schema_anomaly", message="Canvas iCal 解析失败")

    now_cst = now.astimezone(CST) if (now and now.tzinfo) else (now.replace(tzinfo=CST) if now else now_shanghai())
    cutoff = now_cst.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=RETENTION_DAYS)
    items: list[dict[str, Any]] = []
    for component in cal.walk():
        if component.name != "VEVENT":
            continue
        summary = str(component.get("summary", "无标题"))
        description = str(component.get("description", ""))
        url = str(component.get("url", ""))
        uid = str(component.get("uid", summary))
        due_spec = None
        for attr in ("dtstart", "dtend"):
            raw_dt = component.get(attr)
            if raw_dt:
                dt_val = raw_dt.dt
                if isinstance(dt_val, datetime):
                    if dt_val.tzinfo is None:
                        dt_val = dt_val.replace(tzinfo=timezone.utc)
                    due_spec = parse_due(dt_val)
                else:
                    due_spec = parse_due(dt_val, kind_hint="date_only")
                break
        if due_spec is None or due_spec.kind == "none" or due_spec.effective_dt is None:
            continue
        if due_spec.effective_dt < cutoff:
            continue
        course = ""
        for line in description.splitlines():
            clean = line.strip()
            for prefix in ("课程:", "Course:", "课程名称:"):
                if clean.startswith(prefix):
                    course = clean.split(":", 1)[1].strip()
                    break
            if course:
                break
        due_date_only = due_spec.kind == "date_only"
        due_ts_value = due_spec.due_display if due_date_only else (due_spec.original_dt or due_spec.effective_dt).isoformat()
        items.append({
            "id": _canvas_extract_stable_id(url, uid),
            "uid": uid,
            "title": summary,
            "course": course,
            "due_str": due_spec.due_display,
            "due_ts": due_ts_value,
            "due_date_only": due_date_only,
            "remote_status": "unknown",
        })
    return UpstreamFetchResult(True, "ok", items=items, confirmed_scopes=1, unconfirmed_scopes=0)


def _haoke_is_auth_error(code: Any = None, message: str = "", http_status: int | None = None) -> bool:
    if http_status in (401, 403):
        return True
    if code in _HAOKE_AUTH_CODES:
        return True
    msg_lower = str(message or "").lower()
    return any(kw in msg_lower for kw in _HAOKE_AUTH_KEYWORDS)


def _haoke_parse_date(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        ts = raw / 1000 if raw > 1e12 else raw
        try:
            return datetime.fromtimestamp(ts, tz=CST)
        except (ValueError, OSError):
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            return dt.replace(tzinfo=CST) if dt.tzinfo is None else dt.astimezone(CST)
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=CST)
            except ValueError:
                continue
    return None


def _haoke_parse_remote_status(raw: Mapping[str, Any]) -> str:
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
    for field_name in ("submitStatus", "finishStatus", "stuTaskStatus", "finishFlag", "submitFlag", "taskStatus", "status", "state"):
        if field_name not in raw or raw[field_name] is None:
            continue
        val = raw[field_name]
        if isinstance(val, bool):
            return "submitted" if val else "pending"
        if isinstance(val, int) and field_name in ("submitStatus", "finishStatus", "stuTaskStatus", "finishFlag", "submitFlag"):
            if val in (0, 3):
                return "pending"
            if val in (1, 2):
                return "submitted"
        elif isinstance(val, str):
            key = val.strip().lower()
            if key in submitted_strings:
                return "submitted"
            if key in pending_strings:
                return "pending"
            if key.isdigit() and field_name in ("submitStatus", "finishStatus", "stuTaskStatus", "finishFlag", "submitFlag"):
                num = int(key)
                if num in (0, 3):
                    return "pending"
                if num in (1, 2):
                    return "submitted"
    return "unknown"


def _haoke_normalize_task(raw: Mapping[str, Any], course_name: str, now_cst: datetime) -> dict[str, Any] | None:
    title = (
        raw.get("taskName")
        or raw.get("taskTitle")
        or raw.get("title")
        or raw.get("name")
        or raw.get("courseTaskName")
        or "未命名任务"
    )
    item_id = raw.get("taskId") or raw.get("id") or raw.get("courseTaskId")
    if not item_id:
        return None
    due_ts = None
    for date_field in ("endTime", "gmtEnd", "endDate", "dueDate", "deadline", "expireTime", "limitTime"):
        if raw.get(date_field):
            due_ts = _haoke_parse_date(raw[date_field])
            if due_ts is not None:
                break
    cutoff = now_cst - timedelta(days=RETENTION_DAYS)
    if due_ts is not None:
        if due_ts.year >= 9999:
            return None
        if due_ts < cutoff:
            return None
    return {
        "id": item_id,
        "title": str(title),
        "course": str(course_name),
        "due_ts": due_ts.isoformat() if due_ts else None,
        "remote_status": _haoke_parse_remote_status(raw),
    }


def _safe_int(*values: Any) -> int | None:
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


def _truthy_flag(*values: Any) -> bool:
    for val in values:
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"):
            return True
    return False


def fetch_haoke_readonly(
    u_dir: Path,
    *,
    config: Mapping[str, Any],
    master_key: bytes | None,
    account_id: str | None,
    timeout: float,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> UpstreamFetchResult:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad

    haoke_user = config.get("haoke_username")
    enc_pwd = config.get("haoke_password_encrypted")
    if not haoke_user or not enc_pwd:
        return UpstreamFetchResult(False, "missing_credentials", message="好课凭据未配置")
    password = _decrypt_secret_readonly(enc_pwd, master_key=master_key, account_id=account_id, platform="haoke")
    if not password:
        return UpstreamFetchResult(False, "missing_credentials", message="无法只读解密好课凭据（缺少密钥或密文不匹配）")

    base_url = settings.HAOKE_BASE_URL
    tenant_id = settings.HAOKE_TENANT_ID
    owns = session is None
    sess = session or requests.Session()
    now_cst = now.astimezone(CST) if (now and now.tzinfo) else (now.replace(tzinfo=CST) if now else now_shanghai())
    try:
        headers = {
            "__tenant__": "tongji",
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
        }
        r_key = sess.post(
            f"{base_url}/api/auth/getRsaKey",
            json={"encType": "aes", "requestId": str(uuid.uuid4())},
            headers=headers,
            timeout=timeout,
        )
        if getattr(r_key, "status_code", 200) != 200:
            return UpstreamFetchResult(False, "network_unavailable", message=f"好课登录密钥接口返回 HTTP {r_key.status_code}")
        key_data, err = _parse_json_http_response(r_key)
        if err or not key_data:
            return UpstreamFetchResult(False, "schema_anomaly", message=f"好课登录密钥响应异常 ({err})")
        key_obj = key_data.get("data")
        if key_data.get("code") != 200 or not isinstance(key_obj, dict) or not key_obj.get("key") or not key_obj.get("keyId"):
            return UpstreamFetchResult(False, "schema_anomaly", message="好课登录密钥结构缺失")

        aes_key = base64.b64decode(key_obj["key"])
        enc_pw = base64.b64encode(AES.new(aes_key, AES.MODE_ECB).encrypt(pad(password.encode("utf-8"), 16))).decode("ascii")

        r_login = sess.post(
            f"{base_url}/api/auth/userNoLogin",
            json={
                "autoLogin": False,
                "tenantId": tenant_id,
                "userNo": str(haoke_user),
                "userPassword": enc_pw,
                "keyId": key_obj["keyId"],
                "deviceType": "pc",
                "encType": "aes",
                "requestId": str(uuid.uuid4()),
            },
            headers=headers,
            timeout=timeout,
        )
        login_status = getattr(r_login, "status_code", 200)
        if login_status in (401, 403):
            return UpstreamFetchResult(False, "auth_expired", message="好课登录凭据被拒绝")
        if login_status != 200:
            return UpstreamFetchResult(False, "network_unavailable", message=f"好课登录返回 HTTP {login_status}")
        login_json, err = _parse_json_http_response(r_login)
        if err or not login_json:
            return UpstreamFetchResult(False, "schema_anomaly", message=f"好课登录响应异常 ({err})")
        if login_json.get("code") != 200:
            if _haoke_is_auth_error(code=login_json.get("code"), message=str(login_json.get("message") or "")):
                return UpstreamFetchResult(False, "auth_expired", message="好课登录失败，账号或密码无效")
            return UpstreamFetchResult(False, "network_unavailable", message="好课登录服务返回异常")
        data_obj = login_json.get("data")
        token = (data_obj.get("token") if isinstance(data_obj, dict) else None) or getattr(sess.cookies, "get", lambda *_: None)("haoke-token")
        if not token:
            return UpstreamFetchResult(False, "schema_anomaly", message="好课登录响应缺少 token")

        auth_headers = {**headers, "Authorization": f"Bearer {token}"}
        r_courses = sess.post(
            f"{base_url}/api/teach/instance/listMyClass",
            json={"requestId": str(uuid.uuid4())},
            headers=auth_headers,
            timeout=timeout,
        )
        c_status = getattr(r_courses, "status_code", 200)
        if c_status in (401, 403):
            return UpstreamFetchResult(False, "auth_expired", message=f"好课课程列表鉴权失败 (HTTP {c_status})")
        if c_status != 200:
            return UpstreamFetchResult(False, "network_unavailable", message=f"好课课程列表返回 HTTP {c_status}")
        c_json, err = _parse_json_http_response(r_courses)
        if err or not c_json:
            return UpstreamFetchResult(False, "schema_anomaly", message=f"好课课程列表响应异常 ({err})")
        if c_json.get("code") != 200:
            if _haoke_is_auth_error(code=c_json.get("code"), message=str(c_json.get("message") or "")):
                return UpstreamFetchResult(False, "auth_expired", message="好课会话已失效")
            return UpstreamFetchResult(False, "network_unavailable", message="好课课程列表接口返回失败")
        c_payload = c_json.get("data")
        if not isinstance(c_payload, dict) or not isinstance(c_payload.get("teachClassResponseList"), list):
            return UpstreamFetchResult(False, "schema_anomaly", message="好课课程列表结构缺失")
        courses = c_payload["teachClassResponseList"]

        items_by_id: dict[str, dict[str, Any]] = {}
        confirmed = 0
        unconfirmed_names: list[str] = []

        for course in courses:
            if not isinstance(course, dict):
                continue
            class_id = course.get("classId")
            instance_id = course.get("instanceId")
            cname = str(course.get("instanceName") or course.get("className") or class_id or instance_id or "")
            cid = str(class_id or instance_id or "")
            sources: list[tuple[str, dict[str, Any]]] = []
            if class_id:
                body = {"classId": class_id, "page": {"pageNo": 1, "pageSize": HAOKE_PAGE_SIZE}}
                sources.extend((("listTask", body), ("listEasyTask", body)))
            if instance_id:
                sources.append(("listUnitTask", {"instanceId": instance_id}))
            course_ok = bool(sources)
            course_items: dict[str, dict[str, Any]] = {}
            for endpoint, body in sources:
                rows: list[dict[str, Any]] = []
                if endpoint == "listUnitTask":
                    resp = sess.post(
                        f"{base_url}/api/learn/task/{endpoint}",
                        json={**body, "requestId": str(uuid.uuid4())},
                        headers=auth_headers,
                        timeout=timeout,
                    )
                    if getattr(resp, "status_code", 200) in (401, 403):
                        return UpstreamFetchResult(False, "auth_expired", message="好课会话已失效")
                    if getattr(resp, "status_code", 200) != 200:
                        course_ok = False
                        continue
                    ep_json, ep_err = _parse_json_http_response(resp)
                    if ep_err or not ep_json or ep_json.get("code") != 200 or not isinstance(ep_json.get("data"), dict):
                        course_ok = False
                        continue
                    chapters = ep_json["data"].get("chapterList")
                    if not isinstance(chapters, list):
                        course_ok = False
                        continue
                    for ch in chapters:
                        for lec in (ch.get("lectureList") or []) if isinstance(ch, dict) else ():
                            for t in (lec.get("taskList") or []) if isinstance(lec, dict) else ():
                                if isinstance(t, dict):
                                    rows.append(t)
                else:
                    page_no = 1
                    while page_no <= HAOKE_MAX_PAGES:
                        resp = sess.post(
                            f"{base_url}/api/learn/task/{endpoint}",
                            json={**body, "page": {"pageNo": page_no, "pageSize": HAOKE_PAGE_SIZE}, "requestId": str(uuid.uuid4())},
                            headers=auth_headers,
                            timeout=timeout,
                        )
                        if getattr(resp, "status_code", 200) in (401, 403):
                            return UpstreamFetchResult(False, "auth_expired", message="好课会话已失效")
                        if getattr(resp, "status_code", 200) != 200:
                            course_ok = False
                            break
                        ep_json, ep_err = _parse_json_http_response(resp)
                        if ep_err or not ep_json or ep_json.get("code") != 200 or not isinstance(ep_json.get("data"), dict):
                            course_ok = False
                            break
                        ep_payload = ep_json["data"]
                        page_rows = ep_payload.get("rowList")
                        if not isinstance(page_rows, list):
                            course_ok = False
                            break
                        rows.extend(r for r in page_rows if isinstance(r, dict))
                        page_meta = ep_payload.get("page") if isinstance(ep_payload.get("page"), dict) else {}
                        has_next = _truthy_flag(ep_payload.get("hasNext"), ep_payload.get("hasMore"), page_meta.get("hasNext"), page_meta.get("hasMore"))
                        total_pages = _safe_int(ep_payload.get("pages"), ep_payload.get("totalPages"), ep_payload.get("totalPage"), page_meta.get("pages"), page_meta.get("totalPages"))
                        total_items = _safe_int(ep_payload.get("total"), ep_payload.get("totalCount"), ep_payload.get("totalElements"), page_meta.get("total"), page_meta.get("totalCount"))
                        need_more = (
                            has_next
                            or (total_pages is not None and page_no < total_pages)
                            or (total_items is not None and len(rows) < total_items and len(page_rows) > 0)
                            or (total_pages is None and total_items is None and not has_next and len(page_rows) >= HAOKE_PAGE_SIZE)
                        )
                        if not need_more:
                            break
                        if page_no >= HAOKE_MAX_PAGES:
                            course_ok = False
                            break
                        page_no += 1

                for task in rows:
                    raw_id = task.get("taskId")
                    if not raw_id:
                        continue
                    key = str(raw_id)
                    if key in items_by_id or key in course_items:
                        continue
                    norm = _haoke_normalize_task(task, cname, now_cst)
                    if norm is not None:
                        course_items[key] = {**norm, "course_id": cid}
            if course_ok:
                confirmed += 1
                items_by_id.update(course_items)
            else:
                unconfirmed_names.append(cname or cid or "未知课程")

        items = list(items_by_id.values())
        if unconfirmed_names:
            return UpstreamFetchResult(
                ok=False,
                status="incomplete_upstream",
                items=items,
                message=f"好课有 {len(unconfirmed_names)} 门课程未完整获取",
                confirmed_scopes=confirmed,
                unconfirmed_scopes=len(unconfirmed_names),
                unconfirmed_scope_names=unconfirmed_names,
            )
        return UpstreamFetchResult(True, "ok", items=items, confirmed_scopes=confirmed, unconfirmed_scopes=0)
    except requests.RequestException as exc:
        return UpstreamFetchResult(False, "network_unavailable", message=f"好课网络请求失败: {type(exc).__name__}")
    finally:
        if owns:
            sess.close()


def _zxm_jwt_username(token: str) -> str | None:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload_b64 = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return str(payload.get("username")) if payload.get("username") else None
    except Exception:
        return None


def _zxm_semester_sort_key(semester_text: str) -> tuple[Any, ...]:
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


def _zxm_select_active_courses(records: list[dict[str, Any]]) -> list[str]:
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rec in records:
        cc = rec.get("courseCode")
        if cc and str(cc) not in seen:
            seen.add(str(cc))
            unique.append(rec)
    semesters = [
        str(rec.get("semester_dictText") or rec.get("semester") or rec.get("term") or "").strip()
        for rec in unique
    ]
    semesters = [s for s in semesters if s]
    if not semesters:
        return [str(rec["courseCode"]) for rec in unique]
    latest = max(semesters, key=_zxm_semester_sort_key)
    active = [
        str(rec["courseCode"])
        for rec in unique
        if str(rec.get("semester_dictText") or rec.get("semester") or rec.get("term") or "").strip() == latest
        or rec.get("isCurrent") in (1, "1", True)
    ]
    return active or [str(rec["courseCode"]) for rec in unique]


def _zxm_parse_remote_status(rec: Mapping[str, Any]) -> str:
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
    for field_name in ("submitStatus", "finishStatus", "stuWorkStatus", "workStatus", "status"):
        if field_name not in rec or rec[field_name] is None:
            continue
        val = rec[field_name]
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


def _jeecg_has_more(result_obj: Mapping[str, Any], current_page: int, page_count: int, total_collected: int) -> bool:
    raw_pages = result_obj.get("pages")
    if raw_pages is not None:
        try:
            return int(raw_pages) > current_page
        except (TypeError, ValueError):
            pass
    raw_total = result_obj.get("total")
    if raw_total is not None:
        try:
            return int(raw_total) > total_collected and page_count > 0
        except (TypeError, ValueError):
            pass
    return False


def fetch_zhixuemeng_readonly(
    u_dir: Path,
    *,
    config: Mapping[str, Any],
    master_key: bytes | None,
    account_id: str | None,
    timeout: float,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> UpstreamFetchResult:
    enc_token = config.get("zhixuemeng_token_encrypted")
    if not enc_token:
        return UpstreamFetchResult(False, "missing_credentials", message="智学盟 Token 未配置")
    token = _decrypt_secret_readonly(enc_token, master_key=master_key, account_id=account_id, platform="zhixuemeng")
    if not token:
        return UpstreamFetchResult(False, "missing_credentials", message="无法只读解密智学盟 Token")
    zxm_user = _zxm_jwt_username(token)
    if not zxm_user:
        return UpstreamFetchResult(False, "auth_expired", message="智学盟 Token 无法解析用户身份")

    base_url = settings.ZHIXUEMENG_BASE_URL
    owns = session is None
    sess = session or requests.Session()
    now_cst = now.astimezone(CST) if (now and now.tzinfo) else (now.replace(tzinfo=CST) if now else now_shanghai())
    cutoff = now_cst - timedelta(days=RETENTION_DAYS)
    try:
        course_records: list[dict[str, Any]] = []
        page = 1
        while page <= ZXM_MAX_PAGES:
            params = {"pageSize": "10000", "username": zxm_user}
            if page > 1:
                params["pageNo"] = str(page)
            r = sess.get(f"{base_url}/edu/eduCourseUser/list", params=params, headers={"X-Access-Token": token}, timeout=timeout)
            http_status = getattr(r, "status_code", 200)
            if http_status in (401, 403):
                return UpstreamFetchResult(False, "auth_expired", message=f"智学盟会话已失效 (HTTP {http_status})")
            if http_status >= 400:
                return UpstreamFetchResult(False, "network_unavailable", message=f"智学盟课程列表返回 HTTP {http_status}")
            data, err = _parse_json_http_response(r)
            if err or not data:
                return UpstreamFetchResult(False, "schema_anomaly", message=f"智学盟课程列表结构异常 ({err})")
            if not data.get("success"):
                msg = str(data.get("message") or data.get("msg") or "")
                if data.get("code") in _ZXM_AUTH_CODES or any(k in msg.lower() for k in _ZXM_AUTH_KEYWORDS):
                    return UpstreamFetchResult(False, "auth_expired", message="智学盟 Token 已过期")
                return UpstreamFetchResult(False, "network_unavailable", message="智学盟课程列表接口返回失败")
            result_obj = data.get("result")
            if not isinstance(result_obj, dict) or not isinstance(result_obj.get("records"), list):
                return UpstreamFetchResult(False, "schema_anomaly", message="智学盟课程列表缺少 records")
            recs = [rec for rec in result_obj["records"] if isinstance(rec, dict)]
            course_records.extend(recs)
            if not _jeecg_has_more(result_obj, page, len(recs), len(course_records)):
                break
            if page >= ZXM_MAX_PAGES:
                return UpstreamFetchResult(False, "incomplete_upstream", message="智学盟课程目录分页超限")
            page += 1

        active_codes = _zxm_select_active_courses(course_records)
        items: list[dict[str, Any]] = []
        confirmed = 0
        unconfirmed_names: list[str] = []

        for cc in active_codes:
            c_page = 1
            c_collected = 0
            c_items: list[dict[str, Any]] = []
            c_ok = True
            while c_page <= ZXM_MAX_PAGES:
                params = {"courseCode": cc, "workCls": "10", "pageSize": "10000"}
                if c_page > 1:
                    params["pageNo"] = str(c_page)
                r = sess.get(f"{base_url}/edu/eduCourseWork/todoList", params=params, headers={"X-Access-Token": token}, timeout=timeout)
                http_status = getattr(r, "status_code", 200)
                if http_status in (401, 403):
                    return UpstreamFetchResult(False, "auth_expired", message=f"智学盟会话已失效 (HTTP {http_status})")
                if http_status >= 400:
                    c_ok = False
                    break
                data, err = _parse_json_http_response(r)
                if err or not data:
                    c_ok = False
                    break
                if not data.get("success"):
                    msg = str(data.get("message") or data.get("msg") or "")
                    if data.get("code") in _ZXM_AUTH_CODES or any(k in msg.lower() for k in _ZXM_AUTH_KEYWORDS):
                        return UpstreamFetchResult(False, "auth_expired", message="智学盟 Token 已过期")
                    c_ok = False
                    break
                result_obj = data.get("result")
                if not isinstance(result_obj, dict) or not isinstance(result_obj.get("records"), list):
                    c_ok = False
                    break
                recs = [rec for rec in result_obj["records"] if isinstance(rec, dict)]
                c_collected += len(recs)
                for rec in recs:
                    raw_id = rec.get("id")
                    if raw_id is None or str(raw_id).strip() == "":
                        c_ok = False
                        break
                    due_ts = None
                    end_time_str = str(rec.get("endTime") or "").strip()
                    if end_time_str:
                        try:
                            dt = datetime.strptime(end_time_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
                            if dt < cutoff:
                                continue
                            due_ts = dt.isoformat()
                        except ValueError:
                            pass
                    c_items.append({
                        "id": f"zxm_{raw_id}",
                        "title": str(rec.get("title") or "未命名作业"),
                        "course": str(rec.get("courseName") or ""),
                        "course_id": cc,
                        "due_ts": due_ts,
                        "remote_status": _zxm_parse_remote_status(rec),
                    })
                if not c_ok:
                    break
                if not _jeecg_has_more(result_obj, c_page, len(recs), c_collected):
                    break
                if c_page >= ZXM_MAX_PAGES:
                    c_ok = False
                    break
                c_page += 1
            if c_ok:
                confirmed += 1
                items.extend(c_items)
            else:
                unconfirmed_names.append(cc)

        if unconfirmed_names:
            return UpstreamFetchResult(
                ok=False,
                status="incomplete_upstream",
                items=items,
                message=f"智学盟有 {len(unconfirmed_names)} 门课程未完整获取",
                confirmed_scopes=confirmed,
                unconfirmed_scopes=len(unconfirmed_names),
                unconfirmed_scope_names=unconfirmed_names,
            )
        return UpstreamFetchResult(True, "ok", items=items, confirmed_scopes=confirmed, unconfirmed_scopes=0)
    except requests.RequestException as exc:
        return UpstreamFetchResult(False, "network_unavailable", message=f"智学盟网络请求失败: {type(exc).__name__}")
    finally:
        if owns:
            sess.close()


def _ktp_parse_time(val: Any) -> str | None:
    if not val:
        return None
    dt = None
    if isinstance(val, (int, float)):
        ts = val / 1000 if val > 1e11 else val
        try:
            dt = datetime.fromtimestamp(ts, tz=CST)
        except (ValueError, OSError):
            return None
    elif isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            n = int(s)
            ts = n / 1000 if n > 1e11 else n
            try:
                dt = datetime.fromtimestamp(ts, tz=CST)
            except (ValueError, OSError):
                return None
        else:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(s, fmt).replace(tzinfo=CST)
                    break
                except ValueError:
                    continue
            if dt is None:
                try:
                    dt = datetime.fromisoformat(s)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=CST)
                except ValueError:
                    return None
    return dt.isoformat() if dt else None


def _ktp_homework_submitted(rec: Mapping[str, Any]) -> bool:
    mstatus_str = str(rec.get("mstatus", 0) if rec.get("mstatus") is not None else 0).strip()
    if mstatus_str == "3":
        return False
    if mstatus_str in ("1", "2", "4"):
        return True
    submit_state = str(rec.get("submit_state", "") or "").strip()
    if submit_state in ("4", "5", "6", "7", "8", "9", "10", "11"):
        return True
    return rec.get("submitted") is True


def fetch_ketangpai_readonly(
    u_dir: Path,
    *,
    config: Mapping[str, Any],
    master_key: bytes | None,
    account_id: str | None,
    timeout: float,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> UpstreamFetchResult:
    enc_token = config.get("ketangpai_token_encrypted")
    if not enc_token:
        return UpstreamFetchResult(False, "missing_credentials", message="课堂派 Token 未配置")
    token = _decrypt_secret_readonly(enc_token, master_key=master_key, account_id=account_id, platform="ketangpai")
    if not token:
        return UpstreamFetchResult(False, "missing_credentials", message="无法只读解密课堂派 Token")

    base_url = settings.KETANGPAI_BASE_URL
    owns = session is None
    sess = session or requests.Session()
    headers = {"token": token, "Content-Type": "application/json"}
    try:
        r_courses = sess.post(
            f"{base_url}/courseApi/simpleLists",
            json={"reqtimestamp": int(time.time() * 1000)},
            headers=headers,
            timeout=timeout,
        )
        http_status = getattr(r_courses, "status_code", 200)
        if http_status in (401, 403):
            return UpstreamFetchResult(False, "auth_expired", message=f"课堂派会话已失效 (HTTP {http_status})")
        if http_status >= 400:
            return UpstreamFetchResult(False, "network_unavailable", message=f"课堂派课程列表返回 HTTP {http_status}")
        c_data, err = _parse_json_http_response(r_courses)
        if err or not c_data:
            return UpstreamFetchResult(False, "schema_anomaly", message=f"课堂派课程列表结构异常 ({err})")
        if c_data.get("status") != 1:
            msg = str(c_data.get("message") or c_data.get("msg") or "")
            if c_data.get("code") in _KTP_AUTH_CODES or any(k in msg.lower() for k in _KTP_AUTH_KEYWORDS):
                return UpstreamFetchResult(False, "auth_expired", message="课堂派 Token 已过期")
            return UpstreamFetchResult(False, "network_unavailable", message="课堂派课程列表请求失败")
        payload = c_data.get("data")
        if not isinstance(payload, dict) or not {"lists", "toplists"}.intersection(payload):
            return UpstreamFetchResult(False, "schema_anomaly", message="课堂派课程列表缺少 lists/toplists")
        raw_lists = payload.get("lists", [])
        raw_top = payload.get("toplists", [])
        if not isinstance(raw_lists, list) or not isinstance(raw_top, list):
            return UpstreamFetchResult(False, "schema_anomaly", message="课堂派课程列表类型异常")

        courses: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_top + raw_lists:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            cid = str(item["id"])
            if cid in seen:
                continue
            seen.add(cid)
            courses.append({
                "id": cid,
                "coursename": str(item.get("coursename") or ""),
                "fixTerm": str(item.get("fixTerm") or ""),
                "classending": str(item.get("classending", "0")),
            })

        fix_terms = [c["fixTerm"] for c in courses if c.get("fixTerm")]
        latest_term = max(fix_terms) if fix_terms else ""
        active_courses = [
            c for c in courses
            if (latest_term and c.get("fixTerm") == latest_term) or c.get("classending") == "0"
        ] or courses

        items: list[dict[str, Any]] = []
        confirmed = 0
        unconfirmed_names: list[str] = []

        for c in active_courses:
            cid = c["id"]
            cname = c["coursename"] or cid
            c_ok = True
            c_items: list[dict[str, Any]] = []
            for ctype in (4, 6):
                page = 1
                while page <= KTP_MAX_PAGES:
                    r = sess.post(
                        f"{base_url}/FutureV2/CourseMeans/getCourseContent",
                        json={
                            "courseid": cid,
                            "courserole": 0,
                            "contenttype": ctype,
                            "dirid": "0",
                            "lessonlink": [],
                            "desc": "3",
                            "page": page,
                            "limit": KTP_PAGE_LIMIT,
                            "sort": [],
                            "reqtimestamp": int(time.time() * 1000),
                        },
                        headers=headers,
                        timeout=timeout,
                    )
                    h_st = getattr(r, "status_code", 200)
                    if h_st in (401, 403):
                        return UpstreamFetchResult(False, "auth_expired", message=f"课堂派会话已失效 (HTTP {h_st})")
                    if h_st >= 400:
                        c_ok = False
                        break
                    d, d_err = _parse_json_http_response(r)
                    if d_err or not d:
                        c_ok = False
                        break
                    if d.get("status") != 1:
                        msg = str(d.get("message") or d.get("msg") or "")
                        if d.get("code") in _KTP_AUTH_CODES or any(k in msg.lower() for k in _KTP_AUTH_KEYWORDS):
                            return UpstreamFetchResult(False, "auth_expired", message="课堂派 Token 已过期")
                        c_ok = False
                        break
                    content = d.get("data")
                    if not isinstance(content, dict) or ("lists" not in content and "list" not in content):
                        c_ok = False
                        break
                    recs = content["lists"] if "lists" in content else content["list"]
                    if not isinstance(recs, list):
                        c_ok = False
                        break
                    for rec in recs:
                        if not isinstance(rec, dict) or rec.get("id") in (None, ""):
                            c_ok = False
                            break
                        raw_id = rec["id"]
                        if ctype == 4:
                            is_sub = _ktp_homework_submitted(rec)
                            item_id = f"ktp_hw_{raw_id}"
                            title = str(rec.get("title") or "未命名作业")
                        else:
                            sub_state = rec.get("submit_state")
                            over = rec.get("over", 0)
                            is_sub = (sub_state not in (0, "0", None, "")) or (over in (1, "1", True)) or (rec.get("submitted") is True)
                            item_id = f"ktp_test_{raw_id}"
                            title = str(rec.get("title") or "随堂测试")
                        c_items.append({
                            "id": item_id,
                            "title": title,
                            "course": cname,
                            "course_id": cid,
                            "due_ts": _ktp_parse_time(rec.get("endtime")),
                            "remote_status": "submitted" if is_sub else "pending",
                        })
                    if not c_ok:
                        break
                    raw_pt = content.get("pageTotal")
                    if raw_pt is None:
                        if len(recs) >= KTP_PAGE_LIMIT:
                            c_ok = False
                        break
                    try:
                        pt = int(raw_pt)
                    except (TypeError, ValueError):
                        c_ok = False
                        break
                    if page >= pt:
                        break
                    if page >= KTP_MAX_PAGES:
                        c_ok = False
                        break
                    page += 1
            if c_ok:
                confirmed += 1
                items.extend(c_items)
            else:
                unconfirmed_names.append(cname)

        if unconfirmed_names:
            return UpstreamFetchResult(
                ok=False,
                status="incomplete_upstream",
                items=items,
                message=f"课堂派有 {len(unconfirmed_names)} 门课程未完整获取",
                confirmed_scopes=confirmed,
                unconfirmed_scopes=len(unconfirmed_names),
                unconfirmed_scope_names=unconfirmed_names,
            )
        return UpstreamFetchResult(True, "ok", items=items, confirmed_scopes=confirmed, unconfirmed_scopes=0)
    except requests.RequestException as exc:
        return UpstreamFetchResult(False, "network_unavailable", message=f"课堂派网络请求失败: {type(exc).__name__}")
    finally:
        if owns:
            sess.close()


def _zhs_normalize_item(raw: Mapping[str, Any], *, course_name: str, remote_status: str) -> dict[str, Any] | None:
    raw_id = None
    for key in _ZHS_TASK_ID_FIELDS:
        val = raw.get(key)
        if val is not None and str(val).strip() != "":
            raw_id = val
            break
    if raw_id is None:
        return None
    title = raw.get("title") or raw.get("name") or raw.get("workName") or raw.get("taskName") or "智慧树任务"
    due_str = raw.get("due_str") or raw.get("endTime") or raw.get("deadline") or ""
    due_ts = raw.get("due_ts") or raw.get("endTimeStamp") or raw.get("deadlineTs")
    resolved_due_ts = str(due_ts) if due_ts else None
    if not resolved_due_ts and due_str:
        spec = parse_due(due_str)
        if spec.effective_dt is not None:
            resolved_due_ts = (spec.original_dt or spec.effective_dt).isoformat()
    item_id = str(raw_id) if str(raw_id).startswith("zhs_") else f"zhs_{raw_id}"
    return {
        "id": item_id,
        "title": str(title),
        "course": str(raw.get("course") or raw.get("courseName") or course_name),
        "due_ts": resolved_due_ts,
        "remote_status": normalize_remote_status(remote_status),
    }


def fetch_zhihuishu_readonly(
    u_dir: Path,
    *,
    config: Mapping[str, Any],
    master_key: bytes | None,
    account_id: str | None,
    timeout: float,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> UpstreamFetchResult:
    cookies: Any = None
    course_meta: list[dict[str, Any]] = []

    api_meta, api_err = _read_json_readonly(u_dir / "zhihuishu_api_meta.json")
    if api_err is None and isinstance(api_meta, dict) and api_meta.get("cookies_encrypted"):
        decrypted = _decrypt_secret_readonly(
            api_meta.get("cookies_encrypted"),
            master_key=master_key,
            account_id=account_id,
            platform="zhihuishu",
        )
        if decrypted:
            try:
                cookies = json.loads(decrypted)
            except json.JSONDecodeError:
                cookies = None
        if isinstance(api_meta.get("course_meta"), list):
            course_meta = [c for c in api_meta["course_meta"] if isinstance(c, dict)]

    if not cookies or not course_meta:
        legacy, legacy_err = _read_json_readonly(u_dir / "zhihuishu_cookies.json")
        if legacy_err is None and isinstance(legacy, dict) and legacy.get("cookies") and isinstance(legacy.get("course_meta"), list):
            cookies = legacy["cookies"]
            course_meta = [c for c in legacy["course_meta"] if isinstance(c, dict)]

    if not cookies or not course_meta:
        return UpstreamFetchResult(
            False,
            "missing_credentials",
            message="智慧树缺少只读 API 会话元数据（zhihuishu_api_meta.json）；只读模式不会启动或写入浏览器 Profile",
        )

    owns = session is None
    sess = session or requests.Session()
    try:
        if hasattr(sess, "headers") and isinstance(sess.headers, Mapping):
            sess.headers.update({
                "User-Agent": _USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Referer": f"https://{ZHIHUISHU_SMART_COURSE_HOST}/",
            })
        if hasattr(sess, "cookies") and hasattr(sess.cookies, "set"):
            if isinstance(cookies, dict):
                for k, v in cookies.items():
                    sess.cookies.set(str(k), str(v))
            elif isinstance(cookies, list):
                for c in cookies:
                    if isinstance(c, dict) and c.get("name") is not None:
                        kwargs = {}
                        if c.get("domain"):
                            kwargs["domain"] = c["domain"]
                        if c.get("path"):
                            kwargs["path"] = c["path"]
                        sess.cookies.set(str(c["name"]), str(c.get("value", "")), **kwargs)

        items_by_id: dict[str, dict[str, Any]] = {}
        confirmed = 0
        unconfirmed_names: list[str] = []
        auth_rejected = False
        schema_failures = 0

        for course in course_meta:
            cname = str(course.get("course") or course.get("courseName") or course.get("course_id") or "未命名课程")
            api_url = str(course.get("api_url") or ZHIHUISHU_TASK_LIST_API_URL)
            base_params = dict(course.get("params") or {})
            if not base_params:
                for key in ("recruitAndCourseId", "courseId", "classId", "mapUid"):
                    if course.get(key):
                        base_params[key] = course[key]
            groups_ok = 0
            course_items: list[dict[str, Any]] = []
            course_schema_failed = False

            for finish_flag, r_status in ((0, "pending"), (1, "submitted")):
                page = 1
                group_rows: list[dict[str, Any]] = []
                group_ok = False
                while page <= ZHS_MAX_PAGES:
                    params = {**base_params, "status": finish_flag, "finishStatus": finish_flag}
                    if page > 1:
                        params["pageNo"] = page
                        params["pageNum"] = page
                        params["page"] = page
                    resp = sess.get(api_url, params=params, timeout=timeout)
                    h_st = getattr(resp, "status_code", 200)
                    if h_st in (401, 403):
                        auth_rejected = True
                        break
                    if h_st >= 400:
                        break
                    payload, err = _parse_json_http_response(resp)
                    if err or not payload:
                        course_schema_failed = True
                        break
                    code = payload.get("code")
                    msg = str(payload.get("message") or payload.get("msg") or "").lower()
                    if code in _ZHS_AUTH_CODES or any(k in msg for k in _ZHS_AUTH_KEYWORDS):
                        auth_rejected = True
                        break
                    if code not in (None, 200, 0):
                        break
                    data = payload.get("data")
                    if not isinstance(data, list):
                        course_schema_failed = True
                        break
                    if data:
                        anomaly = sync_credibility.validate_non_empty_records_schema(
                            data,
                            [_ZHS_TASK_ID_FIELDS, _ZHS_TASK_TITLE_FIELDS],
                            entity_name="zhihuishu_tasks",
                        )
                        if anomaly is not None:
                            course_schema_failed = True
                            break
                    for raw in data:
                        norm = _zhs_normalize_item(raw, course_name=cname, remote_status=r_status)
                        if norm is not None:
                            group_rows.append(norm)
                    has_more = False
                    for key in ("pages", "totalPage", "pageTotal"):
                        if payload.get(key) is not None:
                            try:
                                has_more = int(payload[key]) > page
                            except (TypeError, ValueError):
                                has_more = False
                            break
                    else:
                        if isinstance(payload.get("hasNext"), bool):
                            has_more = payload["hasNext"]
                    if not has_more:
                        group_ok = True
                        break
                    if page >= ZHS_MAX_PAGES:
                        break
                    page += 1
                if auth_rejected:
                    break
                if group_ok:
                    groups_ok += 1
                    course_items.extend(group_rows)
            if auth_rejected:
                return UpstreamFetchResult(False, "auth_expired", message="智慧树 Cookie 会话已失效或触发风控")
            if groups_ok == 2:
                confirmed += 1
                for item in course_items:
                    items_by_id.setdefault(item["id"], item)
            else:
                if course_schema_failed:
                    schema_failures += 1
                unconfirmed_names.append(cname)

        items = list(items_by_id.values())
        if confirmed == 0 and schema_failures == len(unconfirmed_names) and schema_failures > 0:
            return UpstreamFetchResult(False, "schema_anomaly", message="智慧树任务接口结构异常")
        if unconfirmed_names:
            return UpstreamFetchResult(
                ok=False,
                status="incomplete_upstream",
                items=items,
                message=f"智慧树有 {len(unconfirmed_names)} 门课程未完整获取",
                confirmed_scopes=confirmed,
                unconfirmed_scopes=len(unconfirmed_names),
                unconfirmed_scope_names=unconfirmed_names,
            )
        return UpstreamFetchResult(True, "ok", items=items, confirmed_scopes=confirmed, unconfirmed_scopes=0)
    except requests.RequestException as exc:
        return UpstreamFetchResult(False, "network_unavailable", message=f"智慧树网络请求失败: {type(exc).__name__}")
    finally:
        if owns:
            sess.close()


class _OJTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_thead = False
        self.in_tr = False
        self.in_td = False
        self.rows: list[list[dict[str, Any]]] = []
        self._row: list[dict[str, Any]] = []
        self._text: list[str] = []
        self._hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if tag == "thead":
            self.in_thead = True
        elif tag == "tr" and not self.in_thead:
            self.in_tr = True
            self._row = []
        elif tag == "td" and self.in_tr:
            self.in_td = True
            self._text = []
            self._hrefs = []
        elif tag == "a" and self.in_td:
            href = attrs_dict.get("href")
            if href:
                self._hrefs.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "thead":
            self.in_thead = False
        elif tag == "tr" and self.in_tr:
            self.in_tr = False
            if self._row:
                self.rows.append(self._row)
        elif tag == "td" and self.in_td:
            self.in_td = False
            text = re.sub(r"\s+", " ", "".join(self._text)).strip()
            self._row.append({"text": text, "hrefs": list(self._hrefs)})

    def handle_data(self, data: str) -> None:
        if self.in_td:
            self._text.append(data)


def _oj_parse_finish_time(raw_time: str) -> str | None:
    text = (raw_time or "").strip()
    if not text or text.startswith("0000-00-00"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CST).isoformat()
        except ValueError:
            continue
    return None


def parse_tongji_oj_assignments_html_readonly(html: str, *, now: datetime | None = None) -> tuple[list[dict[str, Any]], int, list[str], str | None]:
    """Pure read-only parser for ``/index.php/assignments`` HTML (always ``remote_status="unknown"``)."""
    text = html or ""
    anomaly = sync_credibility.classify_http_200_anomaly(text, expected_kind="html")
    if anomaly is not None and anomaly.is_login_html:
        return [], 0, [], "auth_expired"
    truncated = bool(anomaly is not None and anomaly.anomaly_code == "truncated_html_document")

    heading_pattern = re.compile(
        r'<h2[^>]*\bdata-id=["\'](\d+)["\'][^>]*>.*?<a[^>]*>(.*?)</a>.*?</h2>',
        re.DOTALL | re.IGNORECASE,
    )
    headings = list(heading_pattern.finditer(text))
    now_cst = now.astimezone(CST) if (now and now.tzinfo) else (now.replace(tzinfo=CST) if now else now_shanghai())
    cutoff = now_cst - timedelta(days=RETENTION_DAYS)

    items: list[dict[str, Any]] = []
    confirmed = 0
    unconfirmed_names: list[str] = []
    recognized = False

    for index, match in enumerate(headings):
        course_id = match.group(1).strip()
        raw_course_title = re.sub(r"<[^>]+>", "", match.group(2)).strip()
        if course_id in ("0", "1"):
            recognized = True
            continue
        course_name = re.sub(rf"^{re.escape(course_id)}\s*:\s*", "", re.sub(r"\s+", " ", raw_course_title)).strip()
        course_name = re.sub(r"^\d+\s*:\s*", "", course_name).strip()
        if not course_name:
            continue

        div_pattern = re.compile(
            rf'<div[^>]*\bid=["\']course{re.escape(course_id)}["\'][^>]*>(.*?)</table>',
            re.DOTALL | re.IGNORECASE,
        )
        section_end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        div_match = div_pattern.search(text, match.end(), section_end)
        if not div_match or "<table" not in div_match.group(1).lower():
            unconfirmed_names.append(course_name)
            continue
        recognized = True

        parser = _OJTableParser()
        parser.feed(div_match.group(1) + "</table>")
        course_items: list[dict[str, Any]] = []
        row_error = False
        for row in parser.rows:
            if len(row) < 8:
                if row and row[0]["text"] and "nothing to display" not in row[0]["text"].lower():
                    row_error = True
                continue
            title = row[0]["text"]
            prob_cell = row[2]
            finish_time = row[6]["text"]
            status_text = (row[7]["text"] or "").strip().lower()
            if not title or "nothing to display" in title.lower():
                continue
            assignment_id = None
            for href in prob_cell["hrefs"]:
                m_aid = re.search(r"/assignments/problems_list/(\d+)", href)
                if m_aid:
                    assignment_id = m_aid.group(1)
                    break
            due_ts = _oj_parse_finish_time(finish_time)
            valid_time = (not finish_time.strip()) or finish_time.strip().startswith("0000-00-00") or (due_ts is not None)
            if not assignment_id or not valid_time:
                row_error = True
                continue
            m_pcount = re.search(r"(\d+)\s*problems?", prob_cell["text"], re.IGNORECASE)
            problem_count = int(m_pcount.group(1)) if m_pcount else 0
            if problem_count <= 0:
                continue
            if status_text and status_text != "open":
                if not due_ts:
                    continue
                try:
                    finish_dt = datetime.fromisoformat(due_ts)
                    if finish_dt.tzinfo is None:
                        finish_dt = finish_dt.replace(tzinfo=CST)
                except ValueError:
                    continue
                if finish_dt < cutoff:
                    continue
            course_items.append({
                "id": f"tjoj_{assignment_id}",
                "assignment_id": str(assignment_id),
                "course_id": course_id,
                "course": course_name,
                "title": title,
                "due_ts": due_ts,
                "remote_status": "unknown",
                "url": TONGJIOJ_ASSIGNMENTS_URL,
            })
        if row_error:
            unconfirmed_names.append(course_name)
        else:
            confirmed += 1
            items.extend(course_items)

    if not recognized:
        return [], 0, unconfirmed_names, "schema_anomaly"
    if truncated and not confirmed:
        return [], 0, unconfirmed_names, "schema_anomaly"
    if truncated and confirmed and not unconfirmed_names:
        unconfirmed_names.append("后续课程列表")
    return items, confirmed, unconfirmed_names, None


def _make_oj_readonly_session() -> requests.Session:
    """Create a read-only Tongji OJ session honoring validated local VPN proxy settings."""
    sess = requests.Session()
    proxy_url = settings.TONGJIOJ_VPN_PROXY_URL
    if proxy_url:
        proxy = urlsplit(proxy_url)
        if (
            proxy.scheme != "http"
            or proxy.hostname not in ("127.0.0.1", "localhost")
            or not proxy.port
            or proxy.username
            or proxy.password
            or proxy.path not in ("", "/")
            or proxy.query
            or proxy.fragment
        ):
            raise ValueError("Invalid OJ VPN proxy configuration")
        sess.trust_env = False
        sess.proxies.update({"http": proxy_url, "https": proxy_url})
    return sess


def fetch_tongjioj_readonly(
    u_dir: Path,
    *,
    config: Mapping[str, Any],
    master_key: bytes | None,
    account_id: str | None,
    timeout: float,
    session: requests.Session | None = None,
    now: datetime | None = None,
    target_url: str = TONGJIOJ_ASSIGNMENTS_URL,
) -> UpstreamFetchResult:
    # Enforce strict read-only URL allowlist BEFORE touching network or cookies.
    safe_url = assert_tongji_oj_readonly_url(target_url)

    enc_cookies = config.get("tongjioj_cookies_encrypted")
    if not enc_cookies:
        return UpstreamFetchResult(
            False,
            "missing_credentials",
            message="同济OJ缺少已保存会话 Cookie（只读模式不会发起登录或写入会话）",
        )
    raw_cookies = _decrypt_secret_readonly(enc_cookies, master_key=master_key, account_id=account_id, platform="tongjioj")
    if not raw_cookies:
        return UpstreamFetchResult(False, "missing_credentials", message="无法只读解密同济OJ会话 Cookie")
    try:
        cookies = json.loads(raw_cookies)
    except json.JSONDecodeError:
        return UpstreamFetchResult(False, "missing_credentials", message="同济OJ会话 Cookie 格式无效")
    if not isinstance(cookies, dict) or not cookies:
        return UpstreamFetchResult(False, "missing_credentials", message="同济OJ会话 Cookie 为空")

    owns = session is None
    if session is not None:
        sess = session
    else:
        try:
            sess = _make_oj_readonly_session()
        except ValueError:
            return UpstreamFetchResult(False, "network_unavailable", message="同济OJ专用代理配置无效")
    try:
        resp = sess.get(
            safe_url,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            cookies={str(k): str(v) for k, v in cookies.items()},
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        return UpstreamFetchResult(False, "network_unavailable", message=f"同济OJ网络请求失败: {type(exc).__name__}")
    finally:
        if owns:
            sess.close()

    status_code = getattr(resp, "status_code", 200)
    if status_code in (301, 302, 303, 307, 308, 401, 403):
        return UpstreamFetchResult(False, "auth_expired", message=f"同济OJ会话已过期或需要重新认证 (HTTP {status_code})")
    if status_code != 200:
        return UpstreamFetchResult(False, "network_unavailable", message=f"同济OJ作业列表返回 HTTP {status_code}")

    items, confirmed, unconfirmed_names, err_status = parse_tongji_oj_assignments_html_readonly(
        getattr(resp, "text", ""),
        now=now,
    )
    if err_status == "auth_expired":
        return UpstreamFetchResult(False, "auth_expired", message="同济OJ返回登录页面，会话已过期")
    if err_status == "schema_anomaly":
        return UpstreamFetchResult(False, "schema_anomaly", message="同济OJ作业列表页面结构异常")
    if unconfirmed_names:
        return UpstreamFetchResult(
            ok=False,
            status="incomplete_upstream",
            items=items,
            message=f"同济OJ有 {len(unconfirmed_names)} 门课程表格异常或被截断",
            confirmed_scopes=confirmed,
            unconfirmed_scopes=len(unconfirmed_names),
            unconfirmed_scope_names=unconfirmed_names,
        )
    return UpstreamFetchResult(True, "ok", items=items, confirmed_scopes=confirmed, unconfirmed_scopes=0)


PLATFORM_FETCHERS: dict[str, Callable[..., UpstreamFetchResult]] = {
    "canvas": fetch_canvas_readonly,
    "haoke": fetch_haoke_readonly,
    "zhixuemeng": fetch_zhixuemeng_readonly,
    "zhihuishu": fetch_zhihuishu_readonly,
    "ketangpai": fetch_ketangpai_readonly,
    "tongjioj": fetch_tongjioj_readonly,
}


# ---------------------------------------------------------------------------
# Cache-Check & Live Orchestration (Zero Writes)
# ---------------------------------------------------------------------------

def _audit_cache_self_consistency(
    platform: str,
    items: list[dict[str, Any]],
    *,
    canvas_aliases: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    seen: set[str] = set()
    duplicates: list[str] = []
    missing_id_count = 0
    invalid_status_items: list[dict[str, Any]] = []
    policy_violations: list[dict[str, Any]] = []
    retained_count = 0
    unparseable_due_count = 0

    for item in items:
        cid = normalize_item_id(platform, item.get("id"), canvas_aliases=canvas_aliases)
        if not cid:
            missing_id_count += 1
        elif cid in seen:
            duplicates.append(cid)
        else:
            seen.add(cid)

        if bool(item.get("retained_after_upstream_drop")):
            retained_count += 1

        raw_status = item.get("remote_status")
        norm_status = normalize_remote_status(raw_status)
        if raw_status is not None and str(raw_status).strip() != "":
            if str(raw_status).strip().lower() not in REMOTE_STATUSES and norm_status == "unknown":
                invalid_status_items.append({"id": cid, "raw_status": str(raw_status)})
        if platform == "tongjioj" and norm_status != "unknown":
            policy_violations.append({
                "code": "tongjioj_remote_status_must_be_unknown",
                "side": "system",
                "id": cid,
                "remote_status": norm_status,
            })

        raw_due = item.get("due_ts")
        if raw_due not in (None, ""):
            spec = parse_due(raw_due, kind_hint="date_only" if item.get("due_date_only") is True else None)
            if spec.kind == "none":
                unparseable_due_count += 1

    return {
        "total": len(items),
        "active": len(items) - retained_count,
        "retained_after_upstream_drop": retained_count,
        "missing_id_count": missing_id_count,
        "duplicate_ids": sorted(set(duplicates)),
        "unparseable_due_count": unparseable_due_count,
        "invalid_status_items": invalid_status_items,
        "policy_violations": policy_violations,
        "schema_ok": (missing_id_count == 0 and not duplicates and not invalid_status_items and not policy_violations),
    }


def _summarize_state_readonly(u_dir: Path, platform: str) -> dict[str, Any]:
    raw, err = _read_json_readonly(u_dir / STATE_FILENAMES[platform])
    if err == "missing":
        return {"present": False, "corrupt": False}
    if err is not None or not isinstance(raw, dict):
        return {"present": True, "corrupt": True, "error": err or "invalid_state_root"}
    return {
        "present": True,
        "corrupt": False,
        "completed": len(raw.get("completed") or []) if isinstance(raw.get("completed"), list) else 0,
        "hidden": len(raw.get("hidden") or []) if isinstance(raw.get("hidden"), list) else 0,
        "deleted": len(raw.get("deleted") or []) if isinstance(raw.get("deleted"), list) else 0,
        "reopened": len(raw.get("reopened") or []) if isinstance(raw.get("reopened"), list) else 0,
        "overrides": len(raw.get("overrides") or {}) if isinstance(raw.get("overrides"), dict) else 0,
    }


def reconcile_user(
    data_dir: Path | str,
    username: str,
    *,
    platforms: list[str] | tuple[str, ...] | None = None,
    mode: str = "live",
    timeout: float = 15.0,
    sessions: Mapping[str, requests.Session] | None = None,
    fetchers: Mapping[str, Callable[..., UpstreamFetchResult]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run strictly read-only reconciliation or cache-check for one user."""
    if mode not in ("live", "cache-check"):
        raise ValueError(f"Unsupported mode: {mode!r}")

    root = Path(data_dir).resolve()
    u_dir = root / "users" / username
    now_cst = now.astimezone(CST) if (now and now.tzinfo) else (now.replace(tzinfo=CST) if now else now_shanghai())

    selected = list(platforms) if platforms else list(PLATFORMS)
    invalid = [p for p in selected if p not in PLATFORM_LABELS]
    if invalid:
        raise ValueError(f"Unsupported platform(s): {', '.join(invalid)}")

    def unavailable(reason):
        return {
            "ok": False,
            "error": reason,
            "mode": mode,
            "user": username,
            "checked_at": now_cst.isoformat(),
            "platforms": {},
            "summary": {"total": len(selected), "ok": 0, "discrepancies": 0, "errors": len(selected), "skipped": 0},
        }

    if not u_dir.is_dir():
        return unavailable("user_dir_not_found")
    if (u_dir / ".tx_wal.json").exists():
        return unavailable("pending_transaction")

    master_key = _load_master_key_readonly(root)
    account_id = _resolve_account_id_readonly(root, username)

    config_raw, config_err = _read_json_readonly(u_dir / "config.json")
    if config_err != "missing" and (config_err or not isinstance(config_raw, dict)):
        return unavailable("invalid_config")
    config = config_raw if (config_err is None and isinstance(config_raw, dict)) else {}

    sync_raw, sync_err = _read_json_readonly(u_dir / "platform_sync_status.json")
    if sync_err != "missing" and (sync_err or not sync_credibility.valid_status_document(sync_raw)):
        return unavailable("invalid_sync_status")
    sync_platforms = sync_raw.get("platforms") if (sync_err is None and isinstance(sync_raw, dict) and isinstance(sync_raw.get("platforms"), dict)) else {}
    credibility_eval = sync_credibility.evaluate_all(sync_platforms, now=now_cst)
    canvas_aliases = _load_canvas_aliases(u_dir)

    fetcher_map = {**PLATFORM_FETCHERS, **(dict(fetchers) if fetchers else {})}
    session_map = dict(sessions) if sessions else {}

    results: dict[str, dict[str, Any]] = {}
    ok_count = 0
    discrepancy_count = 0
    error_count = 0
    skipped_count = 0

    for platform in selected:
        cred_info = inspect_credentials_readonly(
            u_dir,
            platform,
            config=config,
            master_key=master_key,
            account_id=account_id,
        )
        ev = credibility_eval["platforms"][platform]
        credibility_summary = {
            "connection_state": ev["connection_state"],
            "sync_state": ev["sync_state"],
            "credibility": ev["credibility"],
            "is_confirmed": ev["is_confirmed"],
            "is_stale": ev["is_stale"],
            "stale_age_label": ev["stale_age_label"],
            "unconfirmed_scope_count": ev["unconfirmed_scope_count"],
        }
        state_summary = _summarize_state_readonly(u_dir, platform)
        system_items, cache_err = load_system_cache_readonly(u_dir, platform)

        if mode == "cache-check":
            if state_summary.get("corrupt") or (cache_err is not None and cache_err != "missing"):
                error_count += 1
                results[platform] = {
                    "platform": platform,
                    "label": PLATFORM_LABELS[platform],
                    "status": "corrupt_json" if cache_err == "corrupt_json" or state_summary.get("corrupt") else "schema_anomaly",
                    "ok": False,
                    "message": f"本地缓存或状态文件损坏 ({cache_err or state_summary.get('error')})",
                    "credentials": cred_info,
                    "credibility": credibility_summary,
                    "state": state_summary,
                    "cache": None,
                }
                continue

            if cache_err == "missing":
                is_unconfigured = (not cred_info["credentials_present"]) and ev["connection_state"] == "unconfigured"
                status = "unconfigured" if is_unconfigured else "cache_missing"
                if is_unconfigured:
                    skipped_count += 1
                else:
                    error_count += 1
                results[platform] = {
                    "platform": platform,
                    "label": PLATFORM_LABELS[platform],
                    "status": status,
                    "ok": is_unconfigured,
                    "message": "平台未配置" if is_unconfigured else "已配置或曾同步但当前无本地缓存文件",
                    "credentials": cred_info,
                    "credibility": credibility_summary,
                    "state": state_summary,
                    "cache": None,
                }
                continue

            cache_audit = _audit_cache_self_consistency(
                platform,
                system_items or [],
                canvas_aliases=canvas_aliases if platform == "canvas" else None,
            )
            if not cache_audit["schema_ok"]:
                discrepancy_count += 1
                status = "policy_violation" if cache_audit["policy_violations"] else "schema_anomaly"
                ok_flag = False
                msg = "本地缓存存在规则或结构异常"
            elif ev["is_degraded"]:
                ok_count += 1
                status = "degraded_credibility"
                ok_flag = True
                msg = ev["ui_summary"] or "本地缓存可读，同步状态处于降级"
            else:
                ok_count += 1
                status = "ok"
                ok_flag = True
                msg = "本地缓存与同步状态自洽"
            results[platform] = {
                "platform": platform,
                "label": PLATFORM_LABELS[platform],
                "status": status,
                "ok": ok_flag,
                "message": msg,
                "credentials": cred_info,
                "credibility": credibility_summary,
                "state": state_summary,
                "cache": cache_audit,
            }
            continue

        # Live read-only reconciliation mode
        if state_summary.get("corrupt") or cache_err not in (None, "missing"):
            error_count += 1
            results[platform] = {
                "platform": platform,
                "label": PLATFORM_LABELS[platform],
                "status": "corrupt_json" if cache_err == "corrupt_json" or state_summary.get("corrupt") else "schema_anomaly",
                "ok": False,
                "message": f"本地缓存或状态读取失败 ({cache_err or state_summary.get('error')})",
                "credentials": cred_info,
                "credibility": credibility_summary,
                "state": state_summary,
                "diff": None,
            }
            continue

        fetcher = fetcher_map[platform]
        try:
            upstream_res = fetcher(
                u_dir,
                config=config,
                master_key=master_key,
                account_id=account_id,
                timeout=timeout,
                session=session_map.get(platform),
                now=now_cst,
            )
        except TongjiOJBoundaryError as exc:
            error_count += 1
            results[platform] = {
                "platform": platform,
                "label": PLATFORM_LABELS[platform],
                "status": "policy_violation",
                "ok": False,
                "message": str(exc),
                "credentials": cred_info,
                "credibility": credibility_summary,
                "state": state_summary,
                "diff": None,
            }
            continue

        if upstream_res.status == "missing_credentials":
            skipped_count += 1
            results[platform] = {
                "platform": platform,
                "label": PLATFORM_LABELS[platform],
                "status": "missing_credentials",
                "ok": False,
                "message": upstream_res.message or "缺少只读凭据，已跳过实时比对",
                "credentials": cred_info,
                "credibility": credibility_summary,
                "state": state_summary,
                "diff": None,
            }
            continue

        if not upstream_res.ok:
            error_count += 1
            partial_diff = None
            if upstream_res.status == "incomplete_upstream" and system_items is not None:
                partial_diff = reconcile_items(
                    platform,
                    upstream_res.items,
                    system_items,
                    canvas_aliases=canvas_aliases if platform == "canvas" else None,
                )
            results[platform] = {
                "platform": platform,
                "label": PLATFORM_LABELS[platform],
                "status": upstream_res.status,
                "ok": False,
                "message": upstream_res.message,
                "upstream": {
                    "confirmed_scopes": upstream_res.confirmed_scopes,
                    "unconfirmed_scopes": upstream_res.unconfirmed_scopes,
                    "unconfirmed_scope_names": upstream_res.unconfirmed_scope_names,
                },
                "credentials": cred_info,
                "credibility": credibility_summary,
                "state": state_summary,
                "diff": partial_diff,
            }
            continue

        if cache_err == "missing":
            error_count += 1
            results[platform] = {
                "platform": platform, "label": PLATFORM_LABELS[platform], "status": "cache_missing",
                "ok": False, "message": "缺少本地缓存，无法比对", "credentials": cred_info,
                "credibility": credibility_summary, "state": state_summary, "diff": None,
            }
            continue

        diff = reconcile_items(
            platform,
            upstream_res.items,
            system_items or [],
            canvas_aliases=canvas_aliases if platform == "canvas" else None,
        )
        if diff["is_consistent"]:
            ok_count += 1
            status = "ok"
            msg = "上游与系统缓存四维一致"
        else:
            discrepancy_count += 1
            status = "policy_violation" if diff["policy_violations"] else "mismatch"
            msg = "发现上游与系统缓存差异"

        results[platform] = {
            "platform": platform,
            "label": PLATFORM_LABELS[platform],
            "status": status,
            "ok": diff["is_consistent"],
            "message": msg,
            "upstream": {
                "confirmed_scopes": upstream_res.confirmed_scopes,
                "unconfirmed_scopes": upstream_res.unconfirmed_scopes,
            },
            "credentials": cred_info,
            "credibility": credibility_summary,
            "state": state_summary,
            "diff": diff,
        }

    if (u_dir / ".tx_wal.json").exists():
        return unavailable("pending_transaction")
    overall_ok = (ok_count > 0 and discrepancy_count == 0 and error_count == 0
                  and (mode != "live" or skipped_count == 0))
    return {
        "ok": overall_ok,
        "mode": mode,
        "user": username,
        "checked_at": now_cst.isoformat(),
        "config_error": None,
        "sync_status_error": None,
        "platforms": results,
        "summary": {
            "total": len(selected),
            "ok": ok_count,
            "discrepancies": discrepancy_count,
            "errors": error_count,
            "skipped": skipped_count,
        },
    }


def format_human_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"Read-Only Reconciliation Report (mode={report.get('mode')}, user={report.get('user')}, ok={report.get('ok')})",
        f"Checked at: {report.get('checked_at')}",
        "",
    ]
    if report.get("error"):
        lines.append(f"Error: {report['error']}")
        return "\n".join(lines)

    for platform, entry in (report.get("platforms") or {}).items():
        label = entry.get("label", platform)
        status = entry.get("status", "unknown")
        cred = entry.get("credibility") or {}
        creds = entry.get("credentials") or {}
        line = (
            f"- {label} ({platform}): status={status} | "
            f"sync={cred.get('sync_state') or '-'} ({cred.get('credibility') or '-'}) | "
            f"live_ready={creds.get('live_readonly_ready')}"
        )
        diff = entry.get("diff")
        cache = entry.get("cache")
        if isinstance(diff, dict):
            c = diff["counts"]
            line += (
                f" | upstream={c['upstream']} system={c['system_total']} "
                f"(active={c['system_active']}, retained={c['system_retained']}) "
                f"matched={c['matched']} missing={c['missing_in_system']} "
                f"extra={c['extra_in_system']} due_diff={c['due_mismatches']} "
                f"status_diff={c['status_mismatches']}"
            )
        elif isinstance(cache, dict):
            line += (
                f" | cache_total={cache['total']} "
                f"(active={cache['active']}, retained={cache['retained_after_upstream_drop']}) "
                f"schema_ok={cache['schema_ok']}"
            )
        lines.append(line)
        if entry.get("message"):
            lines.append(f"    note: {entry['message']}")

    summary = report.get("summary") or {}
    lines.append("")
    lines.append(
        f"Summary: total={summary.get('total', 0)} ok={summary.get('ok', 0)} "
        f"discrepancies={summary.get('discrepancies', 0)} errors={summary.get('errors', 0)} "
        f"skipped={summary.get('skipped', 0)}"
    )
    return "\n".join(lines)


def _configure_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    default_data_dir = Path(os.environ.get("CANVAS_DASHBOARD_DATA_DIR") or (REPO_ROOT / "data"))
    parser = argparse.ArgumentParser(
        description="Read-only 6-platform reconciliation & cache-check tool (zero disk writes).",
    )
    parser.add_argument("--data-dir", type=Path, default=default_data_dir, help="Path to data directory")
    parser.add_argument("--user", required=True, help="Username under <data-dir>/users/<user>")
    parser.add_argument(
        "--platforms",
        default=",".join(PLATFORMS),
        help="Comma-separated platforms (default: all 6)",
    )
    parser.add_argument(
        "--mode",
        choices=("live", "cache-check"),
        default="live",
        help="live: query upstream read-only and diff against cache; cache-check: offline self-consistency audit",
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds for live mode")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report to stdout")
    args = parser.parse_args(argv)

    selected = [p.strip().lower() for p in str(args.platforms).split(",") if p.strip()]
    try:
        report = reconcile_user(
            args.data_dir,
            args.user,
            platforms=selected,
            mode=args.mode,
            timeout=args.timeout,
        )
    except ValueError as exc:
        err_payload = {"ok": False, "error": str(exc)}
        if args.as_json:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_human_report(report))

    if report.get("error") == "user_dir_not_found":
        return 1
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
