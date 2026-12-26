"""Unified task state machine and Shanghai due-date semantics.

Orthogonal 4 dimensions for all task kinds (platform / custom / track_step / recurring):
- remote_status: "pending" | "submitted" | "unknown"
- local_completion: "none" | "completed" | "reopened"
- ignored: bool
- tracking_state: "active" | "snoozed" | "someday" (+ optional snooze_until)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

SHANGHAI_TZ = timezone(timedelta(hours=8))

REMOTE_STATUSES = frozenset({"pending", "submitted", "unknown"})
LOCAL_COMPLETIONS = frozenset({"none", "completed", "reopened"})
TRACKING_STATES = frozenset({"active", "snoozed", "someday"})

_SUBMITTED_ALIASES = frozenset({
    "submitted",
    "graded",
    "completed",
    "done",
    "turned_in",
    "已提交",
    "已批改",
    "已完成",
})
_PENDING_ALIASES = frozenset({
    "pending",
    "returned",
    "unsubmitted",
    "not_submitted",
    "missing",
    "open",
    "未提交",
    "已退回",
    "待提交",
    "未完成",
})


@dataclass(frozen=True)
class DueInfo:
    """Normalized deadline in Asia/Shanghai timezone."""

    raw: str
    is_date_only: bool
    effective_dt: datetime
    due_day: str
    due_display: str


@dataclass(frozen=True)
class ResolvedTaskState:
    """Resolved presentation and behavior state for a single task."""

    status: str  # "pending" | "completed" | "ignored"
    is_done: bool
    is_ignored: bool
    is_deferred: bool
    surfaced_from_snooze: bool
    hidden_by_track: bool
    visible: bool
    remote_status: str
    local_completion: str
    tracking_state: str
    snooze_until: str | None
    unsubmitted_warning: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "is_done": self.is_done,
            "is_ignored": self.is_ignored,
            "is_deferred": self.is_deferred,
            "surfaced_from_snooze": self.surfaced_from_snooze,
            "hidden_by_track": self.hidden_by_track,
            "visible": self.visible,
            "remote_status": self.remote_status,
            "local_completion": self.local_completion,
            "tracking_state": self.tracking_state,
            "snooze_until": self.snooze_until,
            "unsubmitted_warning": self.unsubmitted_warning,
        }


def to_shanghai(dt: datetime | None = None) -> datetime:
    """Return a timezone-aware datetime in Asia/Shanghai."""
    if dt is None:
        return datetime.now(SHANGHAI_TZ)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(SHANGHAI_TZ)


def shanghai_today_iso(now: datetime | None = None) -> str:
    return to_shanghai(now).date().isoformat()


def parse_due_shanghai(raw: str | None) -> DueInfo | None:
    """Parse a due date/timestamp using unified Asia/Shanghai rules.

    - Pure date (YYYY-MM-DD): effective deadline is that day 23:59:59+08:00;
      display stays YYYY-MM-DD.
    - Exact timestamp with 00:00:00 in Shanghai: normalized to previous day
      23:59:59+08:00; display is previous day YYYY-MM-DD 23:59.
    - Exact timestamp with non-midnight time: kept as-is in Shanghai;
      display is YYYY-MM-DD HH:MM.
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None

    # Optional future hook: delegate to time_semantics.parse_due if present.
    try:
        import time_semantics  # type: ignore

        parse_due = getattr(time_semantics, "parse_due", None)
        if callable(parse_due):
            spec = parse_due(cleaned)
            if spec is not None and getattr(spec, "effective_dt", None) is not None:
                return DueInfo(
                    raw=cleaned,
                    is_date_only=getattr(spec, "kind", None) == "date_only",
                    effective_dt=to_shanghai(spec.effective_dt),
                    due_day=str(spec.due_day),
                    due_display=str(spec.due_display),
                )
    except Exception:
        pass

    if len(cleaned) == 10:
        try:
            parsed_day = date.fromisoformat(cleaned)
        except ValueError:
            parsed_day = None
        if parsed_day is not None and parsed_day.isoformat() == cleaned:
            eff = datetime.combine(parsed_day, time(23, 59, 59), tzinfo=SHANGHAI_TZ)
            return DueInfo(
                raw=cleaned,
                is_date_only=True,
                effective_dt=eff,
                due_day=cleaned,
                due_display=cleaned,
            )

    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    dt_sh = to_shanghai(dt)
    if dt_sh.hour == 0 and dt_sh.minute == 0 and dt_sh.second == 0:
        eff = dt_sh - timedelta(seconds=1)
        return DueInfo(
            raw=cleaned,
            is_date_only=False,
            effective_dt=eff,
            due_day=eff.date().isoformat(),
            due_display=eff.strftime("%Y-%m-%d %H:%M"),
        )
    return DueInfo(
        raw=cleaned,
        is_date_only=False,
        effective_dt=dt_sh,
        due_day=dt_sh.date().isoformat(),
        due_display=dt_sh.strftime("%Y-%m-%d %H:%M"),
    )


def is_overdue(raw: str | None, now: datetime | None = None) -> bool:
    info = parse_due_shanghai(raw)
    if info is None:
        return False
    return to_shanghai(now) > info.effective_dt


def days_overdue(raw: str | None, now: datetime | None = None) -> int | None:
    info = parse_due_shanghai(raw)
    if info is None:
        return None
    now_sh = to_shanghai(now)
    if now_sh <= info.effective_dt:
        return None
    return max(0, (now_sh.date() - info.effective_dt.date()).days)


def format_due_display(raw: str | None) -> str | None:
    info = parse_due_shanghai(raw)
    return info.due_display if info is not None else None


def normalize_remote_status(raw_status: Any = None, *, raw_done: bool | None = None) -> str:
    """Map upstream platform status / done flag into canonical remote_status."""
    if isinstance(raw_status, str):
        key = raw_status.strip().lower()
        if key in REMOTE_STATUSES:
            return key
        if key in _SUBMITTED_ALIASES:
            return "submitted"
        if key in _PENDING_ALIASES:
            return "pending"
    if raw_done is True:
        return "submitted"
    if raw_done is False:
        return "pending"
    return "unknown"


def normalize_local_completion(raw: Any = None) -> str:
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in LOCAL_COMPLETIONS:
            return key
    return "none"


def normalize_tracking_state(raw: Any = None) -> str:
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in TRACKING_STATES:
            return key
    return "active"


def resolve_task_state(
    *,
    is_platform: bool = False,
    remote_status: Any = "unknown",
    local_completion: Any = "none",
    ignored: bool = False,
    tracking_state: Any = "active",
    snooze_until: str | None = None,
    track_status: str | None = None,
    today_iso: str | None = None,
) -> ResolvedTaskState:
    """Resolve unified task state from the 4 orthogonal dimensions + track status.

    Rules (product-locked):
    1. Steps under paused/completed tracks are hidden in both Web and MCP.
    2. ignored=True produces independent status="ignored" and is never mixed into completed.
    3. local_completion=="completed" -> done; "reopened" -> pending (overrides upstream submitted);
       "none" -> follows remote_status == "submitted".
    4. unsubmitted_warning = (is_platform and is_done and remote_status == "pending").
    """
    norm_remote = normalize_remote_status(remote_status)
    norm_local = normalize_local_completion(local_completion)
    norm_tracking = normalize_tracking_state(tracking_state)
    clean_snooze = (
        snooze_until.strip()
        if norm_tracking == "snoozed" and isinstance(snooze_until, str) and snooze_until.strip()
        else None
    )
    hidden_by_track = track_status is not None and track_status != "active"
    is_ignored = bool(ignored)

    if is_ignored:
        is_done = False
        status = "ignored"
    else:
        if norm_local == "completed":
            is_done = True
        elif norm_local == "reopened":
            is_done = False
        else:
            is_done = norm_remote == "submitted"
        status = "completed" if is_done else "pending"

    unsubmitted_warning = bool(is_platform and is_done and norm_remote == "pending")

    today = today_iso or shanghai_today_iso()
    if is_done or is_ignored:
        is_deferred = False
        surfaced = False
    else:
        is_deferred = norm_tracking == "someday" or (
            norm_tracking == "snoozed" and bool(clean_snooze) and clean_snooze > today
        )
        surfaced = norm_tracking == "snoozed" and (
            not clean_snooze or clean_snooze <= today
        )

    return ResolvedTaskState(
        status=status,
        is_done=is_done,
        is_ignored=is_ignored,
        is_deferred=is_deferred,
        surfaced_from_snooze=surfaced,
        hidden_by_track=hidden_by_track,
        visible=not hidden_by_track,
        remote_status=norm_remote,
        local_completion=norm_local,
        tracking_state=norm_tracking,
        snooze_until=clean_snooze,
        unsubmitted_warning=unsubmitted_warning,
    )
