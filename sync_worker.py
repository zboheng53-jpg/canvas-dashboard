"""Standalone asyncio platform sync engine with layered priority queue and two-level rate limiting.

Architecture (Phase 3):
- Pulls jobs from SQLite ``sync_jobs`` via ``db.SyncJobRepo``.
- Layered priority queue:
    - ``PRIORITY_INTERACTIVE = 0`` (P0): Web open / manual refresh jump-the-queue.
    - ``PRIORITY_AGENT = 1`` (P1): Agent 15-minute background polling.
    - ``PRIORITY_SILENT = 2`` (P2): Silent users (on-demand only; skipped from background queue).
- Two-level concurrency control:
    - Global semaphore (default 24, configurable for high-concurrency synthetic tests).
    - Per-account course semaphore (default 4) passed into ``PlatformAdapter.fetch_items``.
- Uses ``httpx.AsyncClient`` when installed (supporting custom ``transport`` injection
  for offline/synthetic load tests) with graceful fallback when ``httpx`` is absent.
- Enforces ``(account_id, session_version, connection_revision)`` writeback guard so
  stale in-flight syncs never overwrite data after account/credential changes.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any

import db
from credential_vault import (
    CredentialRecord,
    CredentialVault,
    IncompleteSyncError,
    ReauthRequiredError,
    SchemaAnomalyError,
    UpstreamTransientError,
)
from platforms.base import (
    NormalizedPlatformItem,
    PlatformAdapter,
    merge_platform_items_with_retention,
)
import sync_credibility
from time_semantics import now_shanghai, now_utc_iso

try:
    import httpx
except ImportError:  # pragma: no cover - graceful degradation when httpx is absent
    httpx = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

PRIORITY_INTERACTIVE = 0  # P0: Web / manual refresh
PRIORITY_AGENT = 1        # P1: Agent 15-min background polling
PRIORITY_SILENT = 2       # P2: Silent user (on-demand only, never queued in background)

DEFAULT_GLOBAL_CONCURRENCY = 24
DEFAULT_PER_ACCOUNT_COURSE_CONCURRENCY = 4
DEFAULT_RETRY_BASE_SECONDS = 30.0
DEFAULT_RETRY_MAX_SECONDS = 600.0


class FallbackAsyncHttpClient:
    """Minimal async HTTP client fallback when ``httpx`` is not installed."""

    def __init__(self, transport: Any = None):
        self._transport = transport
        self.closed = False

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        if callable(self._transport):
            res = self._transport(method, url, **kwargs)
            return await res if asyncio.iscoroutine(res) else res
        raise RuntimeError("httpx is not installed and no custom async transport was provided")

    async def get(self, url: str, **kwargs: Any) -> Any:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        return await self.request("POST", url, **kwargs)

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class SyncJobResult:
    job_id: int
    account_id: str
    platform: str
    status: str  # "succeeded" | "failed" | "cancelled" | "skipped"
    item_count: int = 0
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: float = 0.0
    sync_state: str | None = None


@dataclass
class WorkerStats:
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    skipped: int = 0
    in_flight: int = 0
    peak_concurrency: int = 0
    total_items_synced: int = 0
    guard_aborts: int = 0
    reauth_transitions: int = 0
    latencies_ms: list[float] = field(default_factory=list)


def enqueue_sync_job(
    account_id: str,
    platform: str,
    *,
    priority: int = PRIORITY_AGENT,
    user_tier: str = "agent",
    on_demand: bool = False,
    job_type: str = "sync",
    next_run_at: float | None = None,
    payload: dict[str, Any] | None = None,
    max_attempts: int = 3,
    data_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Enqueue a sync job honoring P0 > P1 > P2 policy.

    Silent users (``user_tier == 'silent'`` or ``priority >= PRIORITY_SILENT``)
    do NOT enter the background queue unless ``on_demand=True`` (which promotes
    the job to ``PRIORITY_INTERACTIVE``).
    """
    is_silent = (user_tier == "silent") or (int(priority) >= PRIORITY_SILENT)
    if is_silent:
        if not on_demand:
            return None
        effective_priority = PRIORITY_INTERACTIVE
    else:
        effective_priority = max(PRIORITY_INTERACTIVE, int(priority))

    repo = db.SyncJobRepo(data_dir)
    job_payload = dict(payload or {})
    job_payload.setdefault("user_tier", user_tier)
    job_payload.setdefault("on_demand", bool(on_demand))

    return repo.enqueue(
        account_id,
        platform,
        job_type=job_type,
        priority=effective_priority,
        next_run_at=next_run_at,
        payload=job_payload,
        max_attempts=max_attempts,
        dedupe=True,
    )


class AsyncSyncWorker:
    """Asyncio sync worker with two-level semaphores, httpx pooling, and writeback guard."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        worker_id: str = "sync-worker-1",
        global_concurrency: int = DEFAULT_GLOBAL_CONCURRENCY,
        per_account_course_concurrency: int = DEFAULT_PER_ACCOUNT_COURSE_CONCURRENCY,
        adapters: dict[str, PlatformAdapter] | None = None,
        http_client: Any = None,
        http_transport: Any = None,
        http_timeout: float = 30.0,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
    ):
        self._data_dir = data_dir
        self.worker_id = worker_id
        self.global_concurrency = max(1, int(global_concurrency))
        self.per_account_course_concurrency = max(1, int(per_account_course_concurrency))
        self.retry_base_seconds = float(retry_base_seconds)

        if adapters is None:
            from platforms.adapters import build_default_adapters
            self._adapters: dict[str, PlatformAdapter] = build_default_adapters(data_dir=data_dir)
        else:
            self._adapters = dict(adapters)
        self._vault = CredentialVault(data_dir)
        self._platform_repo = db.PlatformRepo(data_dir)
        self._job_repo = db.SyncJobRepo(data_dir)

        self._external_http_client = http_client
        self._http_transport = http_transport
        self._http_timeout = float(http_timeout)
        self._http_client: Any = None
        self._owns_http_client = False

        self._global_sem: asyncio.Semaphore | None = None
        self._account_sems: dict[str, asyncio.Semaphore] = {}
        self._stop_event: asyncio.Event | None = None
        self._stop_requested: bool = False
        self.stats = WorkerStats()

    def register_adapter(self, adapter: PlatformAdapter) -> None:
        self._adapters[adapter.platform] = adapter

    def get_adapter(self, platform: str) -> PlatformAdapter | None:
        return self._adapters.get(platform)

    def _get_global_semaphore(self) -> asyncio.Semaphore:
        if self._global_sem is None:
            self._global_sem = asyncio.Semaphore(self.global_concurrency)
        return self._global_sem

    def _get_account_semaphore(self, account_id: str, limit: int | None = None) -> asyncio.Semaphore:
        sem = self._account_sems.get(account_id)
        if sem is None:
            cap = self.per_account_course_concurrency if limit is None else max(1, min(int(limit), self.per_account_course_concurrency))
            sem = asyncio.Semaphore(cap)
            self._account_sems[account_id] = sem
        return sem

    def _ensure_http_client(self) -> Any:
        if self._external_http_client is not None:
            return self._external_http_client
        if self._http_client is not None:
            return self._http_client

        if httpx is not None:
            limits = httpx.Limits(
                max_connections=max(64, self.global_concurrency * 2),
                max_keepalive_connections=max(32, self.global_concurrency),
            )
            kwargs: dict[str, Any] = {
                "timeout": self._http_timeout,
                "limits": limits,
                "follow_redirects": True,
                "trust_env": False,
            }
            if self._http_transport is not None:
                kwargs["transport"] = self._http_transport
            self._http_client = httpx.AsyncClient(**kwargs)
            self._owns_http_client = True
            return self._http_client

        self._http_client = FallbackAsyncHttpClient(transport=self._http_transport)
        self._owns_http_client = True
        return self._http_client

    async def aclose(self) -> None:
        if self._owns_http_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
            self._owns_http_client = False

    async def __aenter__(self) -> "AsyncSyncWorker":
        self._ensure_http_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Writeback Guard: (account_id, session_version, connection_revision)
    # ------------------------------------------------------------------

    def _read_guard_tuple(
        self,
        account_id: str,
        platform: str,
        *,
        conn: Any = None,
    ) -> tuple[str | None, int | None, int | None]:
        """Return ``(user_status, session_version, connection_revision)``."""
        c = conn or db.get_connection(self._data_dir)
        user_row = c.execute(
            "SELECT status, session_version FROM users WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        if user_row is None:
            return None, None, None
        cred_row = c.execute(
            "SELECT connection_revision FROM platform_credentials WHERE account_id = ? AND platform = ?",
            (account_id, platform),
        ).fetchone()
        conn_rev = int(cred_row["connection_revision"]) if cred_row is not None else 0
        return str(user_row["status"]), int(user_row["session_version"]), conn_rev

    def _load_local_states_map(self, account_id: str, platform: str, conn: Any) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM platform_item_states WHERE account_id = ? AND platform = ?",
            (account_id, platform),
        ).fetchall()
        states: dict[str, dict[str, Any]] = {}
        for r in rows:
            states[str(r["item_id"])] = {
                "local_completion": r["local_completion"],
                "ignored": bool(r["ignored"]),
                "deleted": bool(r["deleted"]),
                "expired_deleted": bool(r["expired_deleted"]),
                "completed_archived": bool(r["completed_archived"]),
            }
        return states

    def _load_existing_items(self, account_id: str, platform: str, conn: Any) -> list[dict[str, Any]]:
        existing_rows = conn.execute(
            "SELECT * FROM platform_items WHERE account_id = ? AND platform = ?",
            (account_id, platform),
        ).fetchall()
        existing_items: list[dict[str, Any]] = []
        for r in existing_rows:
            raw = json.loads(r["raw_json"]) if r["raw_json"] else {}
            existing_items.append({
                **raw,
                "id": r["item_id"],
                "platform": r["platform"],
                "title": r["title"],
                "course": r["course"],
                "item_type": r["item_type"],
                "remote_status": r["remote_status"],
                "due_ts": r["due_ts"],
                "due_effective_ts": r["due_effective_ts"],
                "due_str": r["due_str"],
                "url": r["url"],
                "description": r["description"],
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
                "missing_streak": r["missing_streak"],
            })
        return existing_items

    def _replace_items_in_tx(
        self,
        conn: Any,
        account_id: str,
        platform: str,
        existing_items: list[dict[str, Any]],
        merged: list[dict[str, Any]],
        now_utc: str,
    ) -> None:
        merged_ids = {str(it["id"]) for it in merged}
        existing_ids = {str(it["id"]) for it in existing_items}
        for pid in existing_ids - merged_ids:
            conn.execute(
                "DELETE FROM platform_items WHERE account_id = ? AND platform = ? AND item_id = ?",
                (account_id, platform, pid),
            )
        for it in merged:
            item_id = str(it["id"])
            due_ts = it.get("due_ts") or it.get("due_date")
            due_eff = it.get("due_effective_ts") or due_ts
            conn.execute(
                """
                INSERT INTO platform_items
                    (account_id, platform, item_id, title, course, item_type,
                     remote_status, due_ts, due_effective_ts, due_str, url, description,
                     first_seen_at, last_seen_at, missing_streak, raw_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, platform, item_id) DO UPDATE SET
                    title = excluded.title,
                    course = excluded.course,
                    item_type = excluded.item_type,
                    remote_status = excluded.remote_status,
                    due_ts = excluded.due_ts,
                    due_effective_ts = excluded.due_effective_ts,
                    due_str = excluded.due_str,
                    url = excluded.url,
                    description = excluded.description,
                    last_seen_at = excluded.last_seen_at,
                    missing_streak = excluded.missing_streak,
                    raw_json = excluded.raw_json
                """,
                (
                    account_id,
                    platform,
                    item_id,
                    str(it.get("title") or ""),
                    str(it.get("course") or ""),
                    str(it.get("item_type") or "assignment"),
                    str(it.get("remote_status") or "unknown"),
                    str(due_ts) if due_ts is not None else None,
                    str(due_eff) if due_eff is not None else None,
                    str(it.get("due_str")) if it.get("due_str") is not None else None,
                    it.get("url") or None,
                    it.get("description") or None,
                    str(it.get("first_seen_at") or now_utc),
                    str(it.get("last_seen_at") or now_utc),
                    int(it.get("missing_streak") or 0),
                    json.dumps(it, ensure_ascii=False, separators=(",", ":")),
                ),
            )

    @staticmethod
    def _parse_extra_json(row: Any) -> dict[str, Any]:
        if row is None:
            return {}
        raw = row["extra_json"]
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _atomic_writeback(
        self,
        *,
        account_id: str,
        platform: str,
        incoming_items: list[NormalizedPlatformItem | dict[str, Any]],
        expected_session_version: int,
        expected_connection_revision: int,
        retention_days: int,
        now_dt: datetime,
    ) -> tuple[bool, int, str]:
        """Verify guard tuple and atomically persist merged items + complete sync credibility state."""
        now_utc = now_utc_iso(now_dt)
        with db.transaction(self._data_dir, immediate=True) as conn:
            status, sess_ver, conn_rev = self._read_guard_tuple(account_id, platform, conn=conn)
            if (
                status != "active"
                or sess_ver != expected_session_version
                or conn_rev != expected_connection_revision
            ):
                return False, 0, ""

            existing_items = self._load_existing_items(account_id, platform, conn)
            local_states = self._load_local_states_map(account_id, platform, conn)
            merged, report = merge_platform_items_with_retention(
                existing_items,
                incoming_items,
                local_states,
                now_dt,
                retention_days=retention_days,
                return_report=True,
            )
            self._replace_items_in_tx(conn, account_id, platform, existing_items, merged, now_utc)

            sync_state = "complete_empty" if len(merged) == 0 else "complete_success"
            cur_status = conn.execute(
                "SELECT * FROM platform_sync_status WHERE account_id = ? AND platform = ?",
                (account_id, platform),
            ).fetchone()
            connected_at = cur_status["connected_at"] if cur_status else now_utc
            cal_eligible = int(cur_status["calendar_eligible"]) if cur_status else 1
            extra = self._parse_extra_json(cur_status)
            extra.update({
                "sync_state": sync_state,
                "last_complete_sync_at": now_utc,
                "scope_kind": sync_credibility.PLATFORM_SCOPE_KINDS.get(platform, "course"),
                "directory_confirmed": True,
                "confirmed_scopes": extra.get("confirmed_scopes", []),
                "unconfirmed_scopes": [],
                "failed_courses": [],
                "item_counts": sync_credibility._normalize_item_counts(report.to_dict()),
                "anomaly_code": None,
                "anomaly_message": None,
            })
            conn.execute(
                """
                INSERT OR REPLACE INTO platform_sync_status
                    (account_id, platform, connection_state, data_state, connected_at,
                     disconnected_at, last_attempt_at, last_success_at,
                     consecutive_failures, error_code, error_message, calendar_eligible,
                     fetched_at, extra_json)
                VALUES (?, ?, 'connected', 'fresh', ?, NULL, ?, ?, 0, NULL, NULL, ?, ?, ?)
                """,
                (
                    account_id,
                    platform,
                    connected_at or now_utc,
                    now_utc,
                    now_utc,
                    cal_eligible,
                    time.time(),
                    json.dumps(extra, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return True, len(merged), sync_state

    def _atomic_partial_writeback(
        self,
        *,
        account_id: str,
        platform: str,
        exc: IncompleteSyncError,
        expected_session_version: int,
        expected_connection_revision: int,
        retention_days: int,
        now_dt: datetime,
    ) -> tuple[bool, int]:
        """Persist confirmed subset on partial_success while strictly preserving unconfirmed courses."""
        now_utc = now_utc_iso(now_dt)
        with db.transaction(self._data_dir, immediate=True) as conn:
            status, sess_ver, conn_rev = self._read_guard_tuple(account_id, platform, conn=conn)
            if (
                status != "active"
                or sess_ver != expected_session_version
                or conn_rev != expected_connection_revision
            ):
                return False, 0

            existing_items = self._load_existing_items(account_id, platform, conn)
            confirmed_scopes = list(exc.confirmed_scopes or [])
            unconfirmed_scopes = list(exc.unconfirmed_scopes or [])
            item_counts: dict[str, int] = {
                "total": len(existing_items),
                "added": 0,
                "retained": 0,
                "preserved_unconfirmed": len(existing_items),
            }
            merged_count = len(existing_items)

            # Only merge & update platform_items when at least one scope was confirmed;
            # otherwise leave existing cached items strictly untouched.
            if confirmed_scopes:
                confirmed_ids = {str(s["id"]) for s in confirmed_scopes if isinstance(s, dict) and s.get("id")}
                confirmed_names = {str(s["name"]) for s in confirmed_scopes if isinstance(s, dict) and s.get("name")}
                unconfirmed_ids = {str(s["id"]) for s in unconfirmed_scopes if isinstance(s, dict) and s.get("id")}
                unconfirmed_names = (
                    {str(s["name"]) for s in unconfirmed_scopes if isinstance(s, dict) and s.get("name")}
                    | {str(c) for c in (exc.failed_courses or []) if c}
                )
                confirmed_ids -= unconfirmed_ids
                confirmed_names -= unconfirmed_names

                def _is_unconfirmed(item: dict[str, Any]) -> bool:
                    cid = item.get("course_id")
                    cname = item.get("course")
                    if cid and str(cid) in unconfirmed_ids:
                        return True
                    if cname and str(cname) in unconfirmed_names:
                        return True
                    if cid and str(cid) in confirmed_ids:
                        return False
                    if cname and str(cname) in confirmed_names:
                        return False
                    return True

                local_states = self._load_local_states_map(account_id, platform, conn)
                merged, report = merge_platform_items_with_retention(
                    existing_items,
                    list(exc.partial_items or []),
                    local_states,
                    now_dt,
                    retention_days=retention_days,
                    preserve_unseen=_is_unconfirmed,
                    return_report=True,
                )
                self._replace_items_in_tx(conn, account_id, platform, existing_items, merged, now_utc)
                item_counts = sync_credibility._normalize_item_counts(report.to_dict())
                merged_count = len(merged)

            cur_status = conn.execute(
                "SELECT * FROM platform_sync_status WHERE account_id = ? AND platform = ?",
                (account_id, platform),
            ).fetchone()
            extra = self._parse_extra_json(cur_status)
            has_cache = bool(merged_count > 0 or (cur_status and cur_status["last_success_at"]) or confirmed_scopes)
            dir_confirmed = exc.directory_confirmed
            expected_count = None if dir_confirmed is False else exc.expected_scope_count
            extra.update({
                "sync_state": "partial_success",
                "scope_kind": sync_credibility.PLATFORM_SCOPE_KINDS.get(platform, "course"),
                "directory_confirmed": dir_confirmed,
                "expected_scope_count": expected_count,
                "confirmed_scopes": confirmed_scopes,
                "unconfirmed_scopes": unconfirmed_scopes,
                "failed_courses": list(exc.failed_courses or []),
                "item_counts": item_counts,
                "anomaly_code": exc.anomaly_code,
                "anomaly_message": str(exc)[:240] if exc.anomaly_code else None,
            })
            conn.execute(
                """
                INSERT OR REPLACE INTO platform_sync_status
                    (account_id, platform, connection_state, data_state, connected_at,
                     disconnected_at, last_attempt_at, last_success_at,
                     consecutive_failures, error_code, error_message, calendar_eligible,
                     fetched_at, extra_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    platform,
                    cur_status["connection_state"] if cur_status else "connected",
                    "partial" if has_cache else "unavailable",
                    cur_status["connected_at"] if cur_status else now_utc,
                    cur_status["disconnected_at"] if cur_status else None,
                    now_utc,
                    cur_status["last_success_at"] if cur_status else None,
                    int(cur_status["consecutive_failures"]) + 1 if cur_status else 1,
                    exc.code or "sync_incomplete",
                    str(exc)[:240],
                    int(cur_status["calendar_eligible"]) if cur_status else 0,
                    cur_status["fetched_at"] if cur_status else None,
                    json.dumps(extra, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return True, merged_count

    def _record_credibility_failure(
        self,
        account_id: str,
        platform: str,
        *,
        sync_state: str,
        error_code: str,
        error_message: str,
        expected_session_version: int | None = None,
        expected_connection_revision: int | None = None,
        anomaly_code: str | None = None,
        anomaly_message: str | None = None,
        directory_confirmed: bool | None = None,
        connection_state_override: str | None = None,
    ) -> bool:
        """Record schema_anomaly / transient_failure / auth_expired while strictly protecting cache."""
        now_utc = now_utc_iso()
        with db.transaction(self._data_dir, immediate=True) as conn:
            if expected_session_version is not None and expected_connection_revision is not None:
                status, sess_ver, conn_rev = self._read_guard_tuple(account_id, platform, conn=conn)
                if (
                    status != "active"
                    or sess_ver != expected_session_version
                    or conn_rev != expected_connection_revision
                ):
                    return False

            cur_status = conn.execute(
                "SELECT * FROM platform_sync_status WHERE account_id = ? AND platform = ?",
                (account_id, platform),
            ).fetchone()
            item_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM platform_items WHERE account_id = ? AND platform = ?",
                (account_id, platform),
            ).fetchone()
            has_cache = bool(
                (item_row and int(item_row["cnt"]) > 0)
                or (cur_status and cur_status["last_success_at"])
            )
            extra = self._parse_extra_json(cur_status)
            extra.update({
                "sync_state": sync_state,
                "scope_kind": sync_credibility.PLATFORM_SCOPE_KINDS.get(platform, "course"),
                "anomaly_code": anomaly_code if sync_state == "schema_anomaly" else None,
                "anomaly_message": anomaly_message[:240] if (sync_state == "schema_anomaly" and anomaly_message) else None,
            })
            if directory_confirmed is not None:
                extra["directory_confirmed"] = directory_confirmed
                if directory_confirmed is False:
                    extra["expected_scope_count"] = None

            conn_state = connection_state_override or (
                cur_status["connection_state"] if cur_status else "connected"
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO platform_sync_status
                    (account_id, platform, connection_state, data_state, connected_at,
                     disconnected_at, last_attempt_at, last_success_at,
                     consecutive_failures, error_code, error_message, calendar_eligible,
                     fetched_at, extra_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    platform,
                    conn_state,
                    "cached" if has_cache else "unavailable",
                    cur_status["connected_at"] if cur_status else now_utc,
                    cur_status["disconnected_at"] if cur_status else None,
                    now_utc,
                    cur_status["last_success_at"] if cur_status else None,
                    int(cur_status["consecutive_failures"]) + 1 if cur_status else 1,
                    error_code,
                    error_message[:240],
                    int(cur_status["calendar_eligible"]) if cur_status else 0,
                    cur_status["fetched_at"] if cur_status else None,
                    json.dumps(extra, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return True

    def _record_transient_failure(
        self,
        account_id: str,
        platform: str,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        self._record_credibility_failure(
            account_id,
            platform,
            sync_state="transient_failure",
            error_code=error_code,
            error_message=error_message,
        )

    # ------------------------------------------------------------------
    # Job Execution & Scheduling
    # ------------------------------------------------------------------

    async def execute_job(
        self,
        job: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> SyncJobResult:
        """Execute a single claimed job under global + per-account semaphores."""
        job_id = int(job["id"])
        account_id = str(job["account_id"])
        platform = str(job["platform"])
        payload = job.get("payload") or {}
        started = time.perf_counter()

        adapter = self._adapters.get(platform)
        if adapter is None:
            self._job_repo.complete(job_id, status="failed", error=f"no_adapter:{platform}")
            self.stats.failed += 1
            return SyncJobResult(job_id, account_id, platform, "failed", error_code="no_adapter")

        global_sem = self._get_global_semaphore()
        async with global_sem:
            self.stats.in_flight += 1
            if self.stats.in_flight > self.stats.peak_concurrency:
                self.stats.peak_concurrency = self.stats.in_flight
            try:
                user_status, sess_ver, conn_rev = self._read_guard_tuple(account_id, platform)
                if user_status != "active" or sess_ver is None or conn_rev is None:
                    self._job_repo.complete(job_id, status="cancelled", error="account_inactive")
                    self.stats.cancelled += 1
                    self.stats.guard_aborts += 1
                    return SyncJobResult(job_id, account_id, platform, "cancelled", error_code="account_inactive")

                expected_sess = int(payload.get("expected_session_version", sess_ver))
                expected_rev = int(payload.get("expected_connection_revision", conn_rev))
                if sess_ver != expected_sess or conn_rev != expected_rev:
                    self._job_repo.complete(job_id, status="cancelled", error="writeback_guard_mismatch")
                    self.stats.cancelled += 1
                    self.stats.guard_aborts += 1
                    return SyncJobResult(job_id, account_id, platform, "cancelled", error_code="writeback_guard_mismatch")

                sync_status = self._platform_repo.get_sync_status(account_id, platform)
                conn_state = sync_status.get("connection_state", "unconfigured")
                if conn_state in ("needs_reauth", "disconnected", "unconfigured"):
                    self._job_repo.complete(job_id, status="cancelled", error=f"connection_state:{conn_state}")
                    self.stats.skipped += 1
                    return SyncJobResult(job_id, account_id, platform, "skipped", error_code=conn_state)

                http_client = self._ensure_http_client()
                account_sem = self._get_account_semaphore(
                    account_id,
                    limit=adapter.capabilities.max_course_concurrency,
                )
                now_dt = now_shanghai(now)

                async def _do_fetch(cred: CredentialRecord) -> list[NormalizedPlatformItem]:
                    return await adapter.fetch_items(
                        cred,
                        http_client=http_client,
                        course_semaphore=account_sem,
                        now=now_dt,
                    )

                renew_fn = None
                if adapter.capabilities.supports_auto_renew:
                    async def _do_renew(secret: dict[str, Any], _cred: CredentialRecord) -> dict[str, Any]:
                        return await adapter.renew_session(secret, http_client=http_client)
                    renew_fn = _do_renew

                try:
                    incoming = await self._vault.run_with_reauth_async(
                        account_id,
                        platform,
                        _do_fetch,
                        renew_fn=renew_fn,
                    )
                except ReauthRequiredError as exc:
                    self._record_credibility_failure(
                        account_id,
                        platform,
                        sync_state="auth_expired",
                        error_code=exc.code or "needs_reauth",
                        error_message=str(exc),
                        connection_state_override="needs_reauth",
                    )
                    self._job_repo.complete(job_id, status="failed", error=exc.code, retry_delay=None)
                    self.stats.failed += 1
                    self.stats.reauth_transitions += 1
                    return SyncJobResult(
                        job_id,
                        account_id,
                        platform,
                        "failed",
                        error_code=exc.code,
                        error_message=str(exc),
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                        sync_state="auth_expired",
                    )
                except SchemaAnomalyError as exc:
                    wrote = self._record_credibility_failure(
                        account_id,
                        platform,
                        sync_state="schema_anomaly",
                        error_code=exc.anomaly_code,
                        error_message=str(exc),
                        expected_session_version=expected_sess,
                        expected_connection_revision=expected_rev,
                        anomaly_code=exc.anomaly_code,
                        anomaly_message=str(exc),
                    )
                    duration_ms = (time.perf_counter() - started) * 1000.0
                    if not wrote:
                        self._job_repo.complete(job_id, status="cancelled", error="writeback_guard_mismatch")
                        self.stats.cancelled += 1
                        self.stats.guard_aborts += 1
                        return SyncJobResult(
                            job_id,
                            account_id,
                            platform,
                            "cancelled",
                            error_code="writeback_guard_mismatch",
                            duration_ms=duration_ms,
                        )
                    delay = min(
                        DEFAULT_RETRY_MAX_SECONDS,
                        self.retry_base_seconds * (2 ** max(0, int(job.get("attempts", 1)) - 1)),
                    )
                    self._job_repo.complete(job_id, status="failed", error=exc.anomaly_code, retry_delay=delay)
                    self.stats.failed += 1
                    return SyncJobResult(
                        job_id,
                        account_id,
                        platform,
                        "failed",
                        error_code=exc.anomaly_code,
                        error_message=str(exc),
                        duration_ms=duration_ms,
                        sync_state="schema_anomaly",
                    )
                except IncompleteSyncError as exc:
                    wrote, partial_count = self._atomic_partial_writeback(
                        account_id=account_id,
                        platform=platform,
                        exc=exc,
                        expected_session_version=expected_sess,
                        expected_connection_revision=expected_rev,
                        retention_days=adapter.capabilities.retention_days,
                        now_dt=now_dt,
                    )
                    duration_ms = (time.perf_counter() - started) * 1000.0
                    if not wrote:
                        self._job_repo.complete(job_id, status="cancelled", error="writeback_guard_mismatch")
                        self.stats.cancelled += 1
                        self.stats.guard_aborts += 1
                        return SyncJobResult(
                            job_id,
                            account_id,
                            platform,
                            "cancelled",
                            error_code="writeback_guard_mismatch",
                            duration_ms=duration_ms,
                        )
                    delay = min(DEFAULT_RETRY_MAX_SECONDS, self.retry_base_seconds * (2 ** max(0, int(job.get("attempts", 1)) - 1)))
                    self._job_repo.complete(job_id, status="failed", error=exc.code, retry_delay=delay)
                    self.stats.failed += 1
                    return SyncJobResult(
                        job_id,
                        account_id,
                        platform,
                        "failed",
                        item_count=partial_count,
                        error_code=exc.code,
                        error_message=str(exc),
                        duration_ms=duration_ms,
                        sync_state="partial_success",
                    )
                except UpstreamTransientError as exc:
                    self._record_credibility_failure(
                        account_id,
                        platform,
                        sync_state="transient_failure",
                        error_code=exc.code,
                        error_message=str(exc),
                        expected_session_version=expected_sess,
                        expected_connection_revision=expected_rev,
                    )
                    delay = (
                        float(exc.retry_after)
                        if exc.retry_after is not None
                        else min(DEFAULT_RETRY_MAX_SECONDS, self.retry_base_seconds * (2 ** max(0, int(job.get("attempts", 1)) - 1)))
                    )
                    self._job_repo.complete(job_id, status="failed", error=exc.code, retry_delay=delay)
                    self.stats.failed += 1
                    return SyncJobResult(
                        job_id,
                        account_id,
                        platform,
                        "failed",
                        error_code=exc.code,
                        error_message=str(exc),
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                        sync_state="transient_failure",
                    )
                except Exception as exc:
                    logger.warning(
                        "Async sync failed: platform=%s error_type=%s",
                        platform,
                        type(exc).__name__,
                    )
                    self._record_credibility_failure(
                        account_id,
                        platform,
                        sync_state="transient_failure",
                        error_code=type(exc).__name__,
                        error_message="同步失败，稍后重试",
                        expected_session_version=expected_sess,
                        expected_connection_revision=expected_rev,
                    )
                    delay = min(DEFAULT_RETRY_MAX_SECONDS, self.retry_base_seconds * (2 ** max(0, int(job.get("attempts", 1)) - 1)))
                    self._job_repo.complete(job_id, status="failed", error=type(exc).__name__, retry_delay=delay)
                    self.stats.failed += 1
                    return SyncJobResult(
                        job_id,
                        account_id,
                        platform,
                        "failed",
                        error_code=type(exc).__name__,
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                        sync_state="transient_failure",
                    )

                # Atomic writeback with (account_id, session_version, connection_revision) guard
                wrote, count, completed_state = self._atomic_writeback(
                    account_id=account_id,
                    platform=platform,
                    incoming_items=incoming,
                    expected_session_version=expected_sess,
                    expected_connection_revision=expected_rev,
                    retention_days=adapter.capabilities.retention_days,
                    now_dt=now_dt,
                )
                duration_ms = (time.perf_counter() - started) * 1000.0
                self.stats.latencies_ms.append(duration_ms)
                if not wrote:
                    self._job_repo.complete(job_id, status="cancelled", error="writeback_guard_mismatch")
                    self.stats.cancelled += 1
                    self.stats.guard_aborts += 1
                    return SyncJobResult(
                        job_id,
                        account_id,
                        platform,
                        "cancelled",
                        error_code="writeback_guard_mismatch",
                        duration_ms=duration_ms,
                    )

                self._job_repo.complete(job_id, status="succeeded")
                self.stats.succeeded += 1
                self.stats.total_items_synced += count
                return SyncJobResult(
                    job_id,
                    account_id,
                    platform,
                    "succeeded",
                    item_count=count,
                    duration_ms=duration_ms,
                    sync_state=completed_state,
                )
            finally:
                self.stats.in_flight -= 1

    async def run_once(
        self,
        *,
        batch_size: int | None = None,
        now: datetime | None = None,
    ) -> list[SyncJobResult]:
        """Claim up to ``batch_size`` due jobs (P0 before P1) and run them concurrently."""
        limit = int(batch_size) if batch_size is not None else self.global_concurrency
        now_ts = now.timestamp() if now is not None else time.time()
        jobs = self._job_repo.claim_next(self.worker_id, now=now_ts, limit=limit)
        if not jobs:
            return []
        tasks = [asyncio.create_task(self.execute_job(job, now=now)) for job in jobs]
        return list(await asyncio.gather(*tasks))

    async def drain(
        self,
        *,
        batch_size: int | None = None,
        now: datetime | None = None,
        max_rounds: int = 100,
    ) -> list[SyncJobResult]:
        """Drain all currently due jobs across batches until queue is empty."""
        all_results: list[SyncJobResult] = []
        for _ in range(max_rounds):
            batch = await self.run_once(batch_size=batch_size, now=now)
            if not batch:
                break
            all_results.extend(batch)
        return all_results

    def stop(self) -> None:
        self._stop_requested = True
        if self._stop_event is not None:
            self._stop_event.set()

    async def run_forever(self, *, poll_interval: float = 0.5, batch_size: int | None = None) -> None:
        """Continuous worker loop until ``stop()`` is called."""
        self._stop_event = asyncio.Event()
        if self._stop_requested:
            self._stop_event.set()
        while not self._stop_event.is_set():
            results = await self.run_once(batch_size=batch_size)
            if not results and not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval)
                except asyncio.TimeoutError:
                    pass


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _needs_sqlite_migration_first(data_dir: Path) -> bool:
    """Guard against creating an empty app.db that would shadow unmigrated users.json."""
    return (data_dir / "users.json").exists() and not (data_dir / db.DB_FILENAME).exists()


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, worker: AsyncSyncWorker) -> None:
    def _request_stop(signum: int | None = None, _frame: Any = None) -> None:
        logger.info("Received shutdown signal (%s); stopping sync worker gracefully", signum)
        try:
            loop.call_soon_threadsafe(worker.stop)
        except RuntimeError:
            worker.stop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _request_stop, sig)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(sig, _request_stop)
            except (ValueError, OSError):
                pass


async def _run_cli_async(args: argparse.Namespace) -> dict[str, Any]:
    data_dir = db.resolve_data_dir(args.data_dir)
    poll_interval = max(0.05, float(args.poll_interval))

    if _needs_sqlite_migration_first(data_dir):
        logger.warning(
            "Legacy users.json exists without %s in %s; run scripts/migrate_to_sqlite.py --migrate first.",
            db.DB_FILENAME,
            data_dir,
        )
        if args.once:
            return {
                "ok": True,
                "status": "waiting_for_sqlite_migration",
                "processed": 0,
                "adapters": sorted(AsyncSyncWorker(data_dir=data_dir)._adapters.keys()),
            }

    async with AsyncSyncWorker(
        data_dir=data_dir,
        worker_id=args.worker_id,
        global_concurrency=args.global_concurrency,
        per_account_course_concurrency=args.per_account_concurrency,
    ) as worker:
        loop = asyncio.get_running_loop()
        _install_signal_handlers(loop, worker)
        registered = sorted(worker._adapters.keys())
        logger.info(
            "AsyncSyncWorker starting: worker_id=%s data_dir=%s adapters=%s once=%s poll_interval=%.2fs",
            worker.worker_id,
            data_dir,
            ",".join(registered),
            args.once,
            poll_interval,
        )

        if args.once:
            results = await worker.run_once(batch_size=args.batch_size)
            return {
                "ok": True,
                "status": "completed",
                "worker_id": worker.worker_id,
                "adapters": registered,
                "processed": len(results),
                "succeeded": worker.stats.succeeded,
                "failed": worker.stats.failed,
                "cancelled": worker.stats.cancelled,
                "skipped": worker.stats.skipped,
            }

        # Continuous mode: if legacy JSON is still waiting for migration, idle until app.db appears.
        worker._stop_event = asyncio.Event()
        if worker._stop_requested:
            worker._stop_event.set()
        while not worker._stop_event.is_set() and _needs_sqlite_migration_first(data_dir):
            try:
                await asyncio.wait_for(worker._stop_event.wait(), timeout=poll_interval)
            except asyncio.TimeoutError:
                pass
        if not worker._stop_event.is_set():
            await worker.run_forever(poll_interval=poll_interval, batch_size=args.batch_size)
        return {
            "ok": True,
            "status": "stopped",
            "worker_id": worker.worker_id,
            "adapters": registered,
            "succeeded": worker.stats.succeeded,
            "failed": worker.stats.failed,
            "cancelled": worker.stats.cancelled,
            "skipped": worker.stats.skipped,
        }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Canvas Dashboard unified async platform sync worker.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Target data directory (defaults to CANVAS_DASHBOARD_DATA_DIR or ./data).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Claim and process one batch of due sync jobs, then exit.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=_env_float("CANVAS_SYNC_WORKER_POLL_INTERVAL", 2.0),
        help="Seconds to sleep between empty queue polls (default: 2.0).",
    )
    parser.add_argument(
        "--global-concurrency",
        type=int,
        default=_env_int("CANVAS_SYNC_WORKER_CONCURRENCY", DEFAULT_GLOBAL_CONCURRENCY),
        help=f"Maximum concurrent sync jobs across accounts (default: {DEFAULT_GLOBAL_CONCURRENCY}).",
    )
    parser.add_argument(
        "--per-account-concurrency",
        type=int,
        default=_env_int("CANVAS_SYNC_WORKER_PER_ACCOUNT_CONCURRENCY", DEFAULT_PER_ACCOUNT_COURSE_CONCURRENCY),
        help=f"Maximum concurrent course fetches per account (default: {DEFAULT_PER_ACCOUNT_COURSE_CONCURRENCY}).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Maximum due jobs to claim per poll cycle (defaults to --global-concurrency).",
    )
    parser.add_argument(
        "--worker-id",
        type=str,
        default=f"sync-worker-{os.getpid()}",
        help="Unique worker identifier recorded on claimed sync_jobs rows.",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default=os.environ.get("CANVAS_SYNC_WORKER_LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR).",
    )
    parser.add_argument(
        "--json-summary",
        action="store_true",
        help="Print a JSON summary to stdout on exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.poll_interval <= 0:
        parser.error("--poll-interval must be positive")
    if args.global_concurrency < 1:
        parser.error("--global-concurrency must be >= 1")
    if args.per_account_concurrency < 1:
        parser.error("--per-account-concurrency must be >= 1")

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [canvas-sync-worker] %(levelname)s: %(message)s",
    )
    try:
        summary = asyncio.run(_run_cli_async(args))
    except KeyboardInterrupt:
        logger.info("Interrupted by user; exiting cleanly")
        return 0
    finally:
        db.close_all_connections(args.data_dir)

    if args.json_summary:
        print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
