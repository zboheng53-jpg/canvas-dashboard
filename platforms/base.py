"""Unified platform adapter protocol, normalized item model, and 30-day retention merge."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Protocol, runtime_checkable

from task_state import normalize_remote_status, resolve_task_state
from time_semantics import now_shanghai as _now_shanghai, now_utc_iso, parse_due, parse_platform_due, to_shanghai

DEFAULT_RETENTION_DAYS = 30

ITEM_TYPES = frozenset({
    "assignment",
    "exam",
    "quiz",
    "checkin",
    "material",
    "notice",
    "discussion",
    "other",
})

_ITEM_TYPE_ALIASES: dict[str, str] = {
    "assignment": "assignment",
    "homework": "assignment",
    "作业": "assignment",
    "exam": "exam",
    "test": "exam",
    "考试": "exam",
    "quiz": "quiz",
    "测验": "quiz",
    "小测": "quiz",
    "checkin": "checkin",
    "attendance": "checkin",
    "sign": "checkin",
    "签到": "checkin",
    "material": "material",
    "resource": "material",
    "file": "material",
    "资料": "material",
    "课件": "material",
    "notice": "notice",
    "announcement": "notice",
    "通知": "notice",
    "公告": "notice",
    "discussion": "discussion",
    "topic": "discussion",
    "讨论": "discussion",
}


def normalize_item_type(raw: str | None) -> str:
    """Normalize platform-specific item types into the canonical taxonomy."""
    if not raw or not isinstance(raw, str):
        return "assignment"
    cleaned = raw.strip().lower()
    if cleaned in _ITEM_TYPE_ALIASES:
        return _ITEM_TYPE_ALIASES[cleaned]
    if cleaned in ITEM_TYPES:
        return cleaned
    return "other"


@dataclass(frozen=True)
class PlatformCapabilities:
    """Declarative capability metadata for a platform adapter."""

    supports_auto_renew: bool = False
    supports_async_http: bool = True
    requires_browser_fallback: bool = False
    readonly: bool = True
    max_course_concurrency: int = 4
    supports_item_types: tuple[str, ...] = ("assignment",)
    retention_days: int = DEFAULT_RETENTION_DAYS


@dataclass
class NormalizedPlatformItem:
    """Canonical upstream item produced by any PlatformAdapter."""

    id: str
    platform: str
    title: str
    course: str = ""
    item_type: str = "assignment"
    remote_status: str = "unknown"
    due_date_only: bool = False
    due_ts: str | None = None
    due_effective_ts: str | None = None
    due_str: str | None = None
    url: str | None = None
    description: str | None = None
    retained_after_upstream_drop: bool = False
    missing_streak: int = 0
    first_seen_at: str | None = None
    last_seen_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.id = str(self.id)
        self.platform = str(self.platform)
        self.title = str(self.title or "")
        self.course = str(self.course or "")
        self.item_type = normalize_item_type(self.item_type)
        self.remote_status = normalize_remote_status(self.remote_status)
        if self.due_ts and not self.due_effective_ts:
            spec = parse_due(self.due_ts, kind_hint="date_only" if self.due_date_only else None)
            if spec.effective_dt is not None:
                self.due_effective_ts = spec.effective_dt.isoformat()
                if not self.due_str:
                    self.due_str = spec.due_display
                if spec.kind == "date_only":
                    self.due_date_only = True

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = dict(self.raw) if isinstance(self.raw, dict) else {}
        payload.update({
            "id": self.id,
            "platform": self.platform,
            "title": self.title,
            "course": self.course,
            "item_type": self.item_type,
            "remote_status": self.remote_status,
            "due_date_only": bool(self.due_date_only),
            "due_ts": self.due_ts,
            "due_effective_ts": self.due_effective_ts,
            "due_str": self.due_str,
            "url": self.url,
            "description": self.description,
            "retained_after_upstream_drop": bool(self.retained_after_upstream_drop),
            "missing_streak": int(self.missing_streak),
        })
        if self.first_seen_at is not None:
            payload["first_seen_at"] = self.first_seen_at
        if self.last_seen_at is not None:
            payload["last_seen_at"] = self.last_seen_at
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, platform: str | None = None) -> "NormalizedPlatformItem":
        raw_due = data.get("due_ts") or data.get("due_date") or data.get("due")
        due_date_only = bool(data.get("due_date_only", False))
        return cls(
            id=str(data["id"]),
            platform=str(platform or data.get("platform") or ""),
            title=str(data.get("title") or ""),
            course=str(data.get("course") or ""),
            item_type=str(data.get("item_type") or data.get("type") or "assignment"),
            remote_status=str(data.get("remote_status") or "unknown"),
            due_date_only=due_date_only,
            due_ts=str(raw_due) if raw_due is not None else None,
            due_effective_ts=str(data["due_effective_ts"]) if data.get("due_effective_ts") else None,
            due_str=str(data["due_str"]) if data.get("due_str") is not None else None,
            url=data.get("url"),
            description=data.get("description"),
            retained_after_upstream_drop=bool(data.get("retained_after_upstream_drop", False)),
            missing_streak=int(data.get("missing_streak", 0)),
            first_seen_at=data.get("first_seen_at"),
            last_seen_at=data.get("last_seen_at"),
            raw=dict(data),
        )


@runtime_checkable
class PlatformAdapter(Protocol):
    """Unified async protocol implemented by all 6 platform adapters."""

    platform: str
    capabilities: PlatformCapabilities

    async def fetch_items(
        self,
        credential: Any,
        *,
        http_client: Any = None,
        course_semaphore: asyncio.Semaphore | None = None,
        now: datetime | None = None,
    ) -> list[NormalizedPlatformItem]:
        """Fetch and normalize all items for the authenticated account."""
        ...

    async def renew_session(
        self,
        secret_payload: dict[str, Any],
        *,
        http_client: Any = None,
    ) -> dict[str, Any]:
        """Renew short-lived session credentials from saved secret_payload."""
        ...


# ---------------------------------------------------------------------------
# Unified 30-day unfinished overdue retention merge
# ---------------------------------------------------------------------------

def _as_item_dict(item: NormalizedPlatformItem | dict[str, Any]) -> dict[str, Any]:
    if isinstance(item, NormalizedPlatformItem):
        return item.to_dict()
    return dict(item)


def _lookup_local_state(
    local_states: dict[str, dict[str, Any]] | None,
    item_id: str,
    platform: str | None = None,
) -> dict[str, Any]:
    if not local_states:
        return {}
    if item_id in local_states:
        return local_states[item_id] or {}
    if platform:
        composite = f"{platform}:{item_id}"
        if composite in local_states:
            return local_states[composite] or {}
    return {}


def _is_item_unfinished(item: dict[str, Any], state: dict[str, Any]) -> bool:
    """Return True if the item is neither ignored/deleted nor completed."""
    if state.get("deleted") or state.get("expired_deleted"):
        return False
    return resolve_task_state(
        is_platform=True,
        remote_status=normalize_remote_status(item.get("remote_status"), raw_done=item.get("done")),
        local_completion=state.get("local_completion"),
        ignored=bool(state.get("ignored")),
    ).status == "pending"


def _retention_anchor_dt(item: dict[str, Any], state: dict[str, Any]) -> datetime | None:
    """Determine the Shanghai datetime anchor for 30-day retention expiration."""
    raw_eff = item.get("due_effective_ts") if "due_ts" not in state else None
    if raw_eff:
        spec = parse_due(raw_eff)
        if spec.effective_dt is not None:
            return spec.effective_dt

    spec = parse_platform_due(item, state)
    if spec.effective_dt is not None:
        return spec.effective_dt
    if "due_ts" not in state and item.get("due"):
        legacy_due = parse_due(item["due"]).effective_dt
        if legacy_due is not None:
            return legacy_due

    for fallback_key in ("last_seen_at", "first_seen_at"):
        raw_ts = item.get(fallback_key)
        if raw_ts:
            spec = parse_due(raw_ts)
            if spec.effective_dt is not None:
                return spec.original_dt or spec.effective_dt
    return None


@dataclass(frozen=True)
class MergeReport:
    """Summary counters produced by ``merge_platform_items_with_retention``."""

    total: int = 0
    added: int = 0
    updated: int = 0
    retained: int = 0
    preserved_unconfirmed: int = 0
    pruned: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "total": int(self.total),
            "added": int(self.added),
            "updated": int(self.updated),
            "retained": int(self.retained),
            "preserved_unconfirmed": int(self.preserved_unconfirmed),
            "pruned": int(self.pruned),
        }


def merge_platform_items_with_retention(
    existing_items: list[NormalizedPlatformItem | dict[str, Any]],
    incoming_items: list[NormalizedPlatformItem | dict[str, Any]],
    local_states: dict[str, dict[str, Any]] | None,
    now_shanghai: datetime | None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    *,
    preserve_unseen: Callable[[dict], bool] | None = None,
    return_report: bool = False,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], MergeReport]:
    """Merge incoming upstream items with existing cached items under 30-day retention.

    Rules:
    1. Every item present in ``incoming_items`` is kept with
       ``retained_after_upstream_drop=False`` and ``missing_streak=0`` (preserving
       ``first_seen_at`` from ``existing_items`` if available).
    2. An item from ``existing_items`` that disappeared from ``incoming_items`` is
       retained iff:
       - It is still unfinished (not ignored/deleted, not locally completed, and
         not upstream ``submitted`` unless locally ``reopened``), AND
       - Its deadline (or fallback ``last_seen_at``) is within ``retention_days``
         of ``now_shanghai`` (``now_shanghai - anchor_dt <= timedelta(days=retention_days)``).
       Retained items are marked ``retained_after_upstream_drop=True`` and have
       ``missing_streak`` incremented by 1.
    3. Unverified courses keep unobserved rows and their timestamps unchanged.
       Disappeared items older than ``retention_days`` (or already completed/ignored)
       are automatically pruned.
    4. When ``return_report=True``, returns ``(merged_items, MergeReport)``;
       otherwise returns ``merged_items`` for full backward compatibility.
    """
    now_dt = to_shanghai(now_shanghai) if now_shanghai is not None else _now_shanghai()
    now_utc = now_utc_iso(now_dt)
    retention_window = timedelta(days=max(0, int(retention_days)))

    existing_by_id: dict[str, dict[str, Any]] = {}
    for raw in existing_items or []:
        if not isinstance(raw, (dict, NormalizedPlatformItem)):
            continue
        item = _as_item_dict(raw)
        if item.get("id") is None:
            continue
        item_id = str(item["id"])
        existing_by_id[item_id] = item

    merged: list[dict[str, Any]] = []
    seen_incoming: set[str] = set()
    added_count = 0
    updated_count = 0
    retained_count = 0
    preserved_unconfirmed_count = 0
    pruned_count = 0

    for raw in incoming_items or []:
        item = _as_item_dict(raw)
        if item.get("id") is None:
            continue
        item_id = str(item["id"])
        if item_id in seen_incoming:
            continue
        seen_incoming.add(item_id)
        prev = existing_by_id.get(item_id)
        if prev is None:
            added_count += 1
        else:
            updated_count += 1
        item["id"] = item_id
        item["retained_after_upstream_drop"] = False
        item["missing_streak"] = 0
        if prev and prev.get("first_seen_at") and not item.get("first_seen_at"):
            item["first_seen_at"] = prev["first_seen_at"]
        elif not item.get("first_seen_at"):
            item["first_seen_at"] = now_utc
        item["last_seen_at"] = now_utc
        merged.append(item)

    for item_id, existing in existing_by_id.items():
        if item_id in seen_incoming:
            continue
        prev = dict(existing)
        if preserve_unseen is not None and preserve_unseen(prev):
            preserved_unconfirmed_count += 1
            merged.append(prev)
            continue
        state = _lookup_local_state(local_states, item_id, prev.get("platform"))
        if not _is_item_unfinished(prev, state):
            pruned_count += 1
            continue

        anchor = _retention_anchor_dt(prev, state)
        if anchor is None or (now_dt - anchor) > retention_window:
            pruned_count += 1
            continue

        prev["retained_after_upstream_drop"] = True
        prev["missing_streak"] = int(prev.get("missing_streak") or 0) + 1
        retained_count += 1
        merged.append(prev)

    if return_report:
        report = MergeReport(
            total=len(merged),
            added=added_count,
            updated=updated_count,
            retained=retained_count,
            preserved_unconfirmed=preserved_unconfirmed_count,
            pruned=pruned_count,
        )
        return merged, report
    return merged
