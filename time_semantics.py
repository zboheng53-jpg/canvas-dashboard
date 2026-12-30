"""Unified time semantics and deadline engine (single source of truth).

All user-facing calendar days, schedules, and deadlines are anchored to
Asia/Shanghai (UTC+8). Audit timestamps (created_at / updated_at /
completed_at / ledger `at`) use UTC ISO-8601 strings ending with `Z`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

SHANGHAI_TZ = timezone(timedelta(hours=8))

DueKind = Literal["none", "date_only", "exact_dt"]


def to_shanghai(dt: datetime) -> datetime:
    """Convert a datetime to Asia/Shanghai (naive datetimes assume Asia/Shanghai)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(SHANGHAI_TZ)


def now_shanghai(now: datetime | None = None) -> datetime:
    """Return the current (or provided) instant in Asia/Shanghai."""
    if now is None:
        return datetime.now(SHANGHAI_TZ)
    return to_shanghai(now)


def today_shanghai(now: datetime | None = None) -> date:
    """Return today's calendar date in Asia/Shanghai."""
    return now_shanghai(now).date()


def today_shanghai_iso(now: datetime | None = None) -> str:
    """Return today's ISO date string (YYYY-MM-DD) in Asia/Shanghai."""
    return today_shanghai(now).isoformat()


def now_utc_iso(now: datetime | None = None) -> str:
    """Return a UTC ISO-8601 timestamp string ending with 'Z'."""
    if now is None:
        dt = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        dt = now.replace(tzinfo=SHANGHAI_TZ).astimezone(timezone.utc)
    else:
        dt = now.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class DueSpec:
    """Normalized representation of a task deadline."""

    kind: DueKind
    raw: str | None
    effective_dt: datetime | None
    due_day: date | None
    due_display: str | None
    original_dt: datetime | None = None

    def as_deadline(self) -> dict | None:
        """Calendar day and instant shared by HTTP, Agent and browser projections."""
        if self.effective_dt is None or self.due_day is None:
            return None
        return {
            "day": self.due_day.isoformat(),
            "effective_at": self.effective_dt.isoformat(),
            "date_only": self.kind == "date_only",
        }

    def is_overdue(self, now: datetime | None = None) -> bool:
        """Return True iff the deadline has passed at `now` in Asia/Shanghai."""
        if self.effective_dt is None:
            return False
        return now_shanghai(now) > self.effective_dt

    def days_overdue(self, now: datetime | None = None) -> int:
        """Return calendar days overdue (0 if not overdue or overdue on the same day)."""
        if not self.is_overdue(now) or self.due_day is None:
            return 0
        delta = (now_shanghai(now).date() - self.due_day).days
        return max(0, delta)

    def bucket(self, now: datetime | None = None, horizon_days: int = 3) -> str:
        """Classify the deadline into overdue | today | soon | later | nodate."""
        if self.kind == "none" or self.effective_dt is None or self.due_day is None:
            return "nodate"
        now_dt = now_shanghai(now)
        if now_dt > self.effective_dt:
            return "overdue"
        today = now_dt.date()
        if self.due_day == today:
            return "today"
        delta_days = (self.due_day - today).days
        if 0 < delta_days <= horizon_days:
            return "soon"
        return "later"


_NONE_DUE = DueSpec(
    kind="none",
    raw=None,
    effective_dt=None,
    due_day=None,
    due_display=None,
    original_dt=None,
)


def _date_only_spec(d: date, raw: str) -> DueSpec:
    effective_dt = datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=SHANGHAI_TZ)
    return DueSpec(
        kind="date_only",
        raw=raw,
        effective_dt=effective_dt,
        due_day=d,
        due_display=d.isoformat(),
        original_dt=None,
    )


def _exact_dt_spec(dt: datetime, raw: str) -> DueSpec:
    shanghai_dt = to_shanghai(dt)
    if (
        shanghai_dt.hour == 0
        and shanghai_dt.minute == 0
        and shanghai_dt.second == 0
        and shanghai_dt.microsecond == 0
    ):
        effective_dt = shanghai_dt - timedelta(seconds=1)
    else:
        effective_dt = shanghai_dt
    return DueSpec(
        kind="exact_dt",
        raw=raw,
        effective_dt=effective_dt,
        due_day=effective_dt.date(),
        due_display=effective_dt.strftime("%Y-%m-%d %H:%M"),
        original_dt=shanghai_dt,
    )


def parse_due(
    raw_value: str | date | datetime | None,
    *,
    kind_hint: DueKind | None = None,
) -> DueSpec:
    """Parse a raw deadline value into a normalized `DueSpec`.

    Rules:
    - `None` / empty / unparseable -> `kind="none"`.
    - `date` (not `datetime`) or 10-char `YYYY-MM-DD` or `kind_hint="date_only"`
      -> `kind="date_only"`, `effective_dt` at 23:59:59+08:00, `due_display="YYYY-MM-DD"`.
    - Exact `datetime` or ISO datetime string -> `kind="exact_dt"`, converted to
      Asia/Shanghai; exact `00:00:00` is normalized to previous day `23:59:59+08:00`
      with `due_display` as previous day `YYYY-MM-DD 23:59`.
    """
    if raw_value is None:
        return _NONE_DUE

    if isinstance(raw_value, datetime):
        raw_str = raw_value.isoformat()
        if kind_hint == "date_only":
            return _date_only_spec(to_shanghai(raw_value).date(), raw_str)
        return _exact_dt_spec(raw_value, raw_str)

    if isinstance(raw_value, date):
        return _date_only_spec(raw_value, raw_value.isoformat())

    if not isinstance(raw_value, str):
        return _NONE_DUE

    text = raw_value.strip()
    if not text:
        return _NONE_DUE

    if len(text) == 10 or kind_hint == "date_only":
        try:
            d = date.fromisoformat(text)
            return _date_only_spec(d, text)
        except ValueError:
            if kind_hint == "date_only":
                try:
                    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
                    dt = datetime.fromisoformat(normalized)
                    return _date_only_spec(to_shanghai(dt).date(), text)
                except ValueError:
                    return DueSpec("none", text, None, None, None, None)
            return DueSpec("none", text, None, None, None, None)

    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return DueSpec("none", text, None, None, None, None)
    return _exact_dt_spec(dt, text)


def parse_platform_due(item: dict, override: dict | None = None) -> DueSpec:
    if override is not None and "due_ts" in override:
        return parse_due(override["due_ts"])
    if item.get("due_ts"):
        return parse_due(item["due_ts"], kind_hint="date_only" if item.get("due_date_only") else None)
    if item.get("due_date"):
        return parse_due(item["due_date"], kind_hint="date_only")
    return parse_due(item.get("due_str"))


def _coerce_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return to_shanghai(value).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value.strip()[:10])
    raise TypeError(f"Unsupported date value: {type(value).__name__}")


def normalize_semester_monday(d: date | datetime | str) -> date:
    """Align a semester start date to the Monday of the week containing it.

    If `d` is already a Monday (`weekday() == 0`), it is returned unchanged.
    Otherwise, returns `d - timedelta(days=d.weekday())` so `d` itself belongs to Week 1.
    """
    day = _coerce_date(d)
    return day - timedelta(days=day.weekday())


def compute_week_num(
    target_day: date | datetime | str,
    semester_start_monday: date | datetime | str,
) -> int:
    """Compute academic week number (0 before semester starts, 1-indexed from start Monday)."""
    target = _coerce_date(target_day)
    start_monday = normalize_semester_monday(semester_start_monday)
    days_from_start = (target - start_monday).days
    return max(0, days_from_start // 7 + 1)
