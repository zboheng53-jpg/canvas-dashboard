"""Unified task state machine and Shanghai due-date semantics.

Orthogonal 4 dimensions for all task kinds (platform / custom / track_step / recurring):
- remote_status: "pending" | "submitted" | "unknown"
- local_completion: "none" | "completed" | "reopened"
- ignored: bool
- tracking_state: "active" | "snoozed" | "someday" (+ optional snooze_until)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from time_semantics import SHANGHAI_TZ, now_shanghai, parse_due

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

    def as_todo_fields(self) -> dict[str, Any]:
        return {
            "task_status": self.status,
            "done": self.is_done,
            "is_deferred": self.is_deferred,
            "surfaced_from_snooze": self.surfaced_from_snooze,
            "tracking_state": self.tracking_state,
            "snooze_until": self.snooze_until,
        }

def to_shanghai(dt: datetime | None = None) -> datetime:
    return now_shanghai(dt)


def shanghai_today_iso(now: datetime | None = None) -> str:
    return now_shanghai(now).date().isoformat()


def parse_due_shanghai(raw: str | None) -> DueInfo | None:
    """Keep the original return shape for callers of the task-state API."""
    spec = parse_due(raw)
    if spec.effective_dt is None:
        return None
    return DueInfo(
        raw=spec.raw,
        is_date_only=spec.kind == "date_only",
        effective_dt=spec.effective_dt,
        due_day=spec.due_day.isoformat(),
        due_display=spec.due_display,
    )


def is_overdue(raw: str | None, now: datetime | None = None) -> bool:
    return parse_due(raw).is_overdue(now)


def days_overdue(raw: str | None, now: datetime | None = None) -> int | None:
    spec = parse_due(raw)
    return spec.days_overdue(now) if spec.is_overdue(now) else None


def format_due_display(raw: str | None) -> str | None:
    return parse_due(raw).due_display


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


def personal_task_fields(item: dict, *, today_iso=None, track_status=None) -> dict:
    """Shared read projection for one-off todos, track steps and recurring occurrences."""
    state = resolve_task_state(
        local_completion="completed" if item.get("done") or item.get("status") == "completed" else "none",
        ignored=bool(item.get("ignored") or item.get("skipped") or item.get("status") == "skipped"),
        tracking_state=item.get("tracking_state"),
        snooze_until=item.get("snooze_until"),
        track_status=track_status,
        today_iso=today_iso,
    )
    return {
        **state.as_todo_fields(),
        "deadline": parse_due(item.get("due_date"), kind_hint="date_only").as_deadline(),
        "active": state.visible,
    }
