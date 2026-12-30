"""Unit tests for the unified time semantics engine and its integrations."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from icalendar import Calendar

import apple_calendar
import canvas_auth
import recurring_todo_store
import schedule_store
import user_paths
from services import academic as academic_service
from time_semantics import (
    SHANGHAI_TZ,
    compute_week_num,
    normalize_semester_monday,
    now_shanghai,
    now_utc_iso,
    parse_due,
    to_shanghai,
    today_shanghai_iso,
)


def test_clock_helpers_and_utc_z_format():
    utc_dt = datetime(2026, 9, 14, 16, 30, 0, tzinfo=timezone.utc)
    sh = to_shanghai(utc_dt)
    assert sh.tzinfo == SHANGHAI_TZ
    assert sh == datetime(2026, 9, 15, 0, 30, 0, tzinfo=SHANGHAI_TZ)
    assert now_shanghai(utc_dt) == sh
    assert today_shanghai_iso(utc_dt) == "2026-09-15"

    utc_iso = now_utc_iso(sh)
    assert utc_iso == "2026-09-14T16:30:00Z"
    assert now_utc_iso().endswith("Z")


def test_parse_due_none_and_invalid():
    for raw in (None, "", "   ", "not-a-date"):
        spec = parse_due(raw)
        assert spec.kind == "none"
        assert spec.effective_dt is None
        assert spec.due_day is None
        assert spec.due_display is None
        assert spec.is_overdue(datetime(2026, 9, 14, 12, 0, tzinfo=SHANGHAI_TZ)) is False
        assert spec.days_overdue(datetime(2026, 9, 14, 12, 0, tzinfo=SHANGHAI_TZ)) == 0
        assert spec.bucket(datetime(2026, 9, 14, 12, 0, tzinfo=SHANGHAI_TZ)) == "nodate"


def test_parse_due_date_only_end_of_shanghai_day():
    for raw in ("2026-10-28", date(2026, 10, 28)):
        spec = parse_due(raw)
        assert spec.kind == "date_only"
        assert spec.due_day == date(2026, 10, 28)
        assert spec.effective_dt == datetime(2026, 10, 28, 23, 59, 59, tzinfo=SHANGHAI_TZ)
        assert spec.due_display == "2026-10-28"

        # Still due today at 23:59:59 Shanghai time (never prematurely overdue)
        assert spec.is_overdue(datetime(2026, 10, 28, 23, 59, 59, tzinfo=SHANGHAI_TZ)) is False
        assert spec.bucket(datetime(2026, 10, 28, 18, 0, 0, tzinfo=SHANGHAI_TZ)) == "today"

        # Overdue starting next day 00:00:00 Shanghai time
        next_day = datetime(2026, 10, 29, 0, 0, 0, tzinfo=SHANGHAI_TZ)
        assert spec.is_overdue(next_day) is True
        assert spec.days_overdue(next_day) == 1
        assert spec.bucket(next_day) == "overdue"

    # Legacy Canvas cached midnight timestamp with explicit date_only hint stays date_only
    legacy_spec = parse_due("2026-10-28T00:00:00+08:00", kind_hint="date_only")
    assert legacy_spec.kind == "date_only"
    assert legacy_spec.due_day == date(2026, 10, 28)
    assert legacy_spec.due_display == "2026-10-28"


def test_parse_due_exact_midnight_normalizes_to_previous_day_2359():
    for raw in (
        "2026-10-29T00:00:00+08:00",
        "2026-10-28T16:00:00Z",
        "2026-10-29T00:00:00",
        datetime(2026, 10, 29, 0, 0, 0, tzinfo=SHANGHAI_TZ),
    ):
        spec = parse_due(raw)
        assert spec.kind == "exact_dt"
        assert spec.effective_dt == datetime(2026, 10, 28, 23, 59, 59, tzinfo=SHANGHAI_TZ)
        assert spec.due_day == date(2026, 10, 28)
        assert spec.due_display == "2026-10-28 23:59"
        assert spec.original_dt == datetime(2026, 10, 29, 0, 0, 0, tzinfo=SHANGHAI_TZ)
        assert spec.is_overdue(datetime(2026, 10, 28, 23, 59, 59, tzinfo=SHANGHAI_TZ)) is False
        assert spec.is_overdue(datetime(2026, 10, 29, 0, 0, 0, tzinfo=SHANGHAI_TZ)) is True

    # Non-midnight exact datetime keeps its exact instant
    exact = parse_due("2026-10-29T14:30:00+08:00")
    assert exact.kind == "exact_dt"
    assert exact.effective_dt == datetime(2026, 10, 29, 14, 30, 0, tzinfo=SHANGHAI_TZ)
    assert exact.due_day == date(2026, 10, 29)
    assert exact.due_display == "2026-10-29 14:30"
    assert exact.is_overdue(datetime(2026, 10, 29, 14, 30, 0, tzinfo=SHANGHAI_TZ)) is False
    assert exact.is_overdue(datetime(2026, 10, 29, 14, 30, 1, tzinfo=SHANGHAI_TZ)) is True
    assert exact.days_overdue(datetime(2026, 10, 29, 15, 0, 0, tzinfo=SHANGHAI_TZ)) == 0


def test_due_spec_buckets_with_custom_horizon():
    now = datetime(2026, 10, 20, 10, 0, tzinfo=SHANGHAI_TZ)
    assert parse_due("2026-10-19").bucket(now) == "overdue"
    assert parse_due("2026-10-20").bucket(now) == "today"
    assert parse_due("2026-10-23").bucket(now, horizon_days=3) == "soon"
    assert parse_due("2026-10-24").bucket(now, horizon_days=3) == "later"
    assert parse_due("2026-10-24").bucket(now, horizon_days=7) == "soon"


def test_semester_monday_alignment_and_week_num(tmp_path, monkeypatch):
    # 2026-09-14 is Monday; 2026-09-16 is Wednesday (same week); 2026-09-20 is Sunday (same week)
    assert normalize_semester_monday("2026-09-14") == date(2026, 9, 14)
    assert normalize_semester_monday(date(2026, 9, 16)) == date(2026, 9, 14)
    assert normalize_semester_monday("2026-09-20") == date(2026, 9, 14)

    assert compute_week_num("2026-09-13", "2026-09-14") == 0
    assert compute_week_num("2026-09-14", "2026-09-14") == 1
    assert compute_week_num("2026-09-16", "2026-09-16") == 1
    assert compute_week_num("2026-09-20", "2026-09-14") == 1
    assert compute_week_num("2026-09-21", "2026-09-14") == 2

    # services/academic.py single-term fallback returns Monday-aligned semester_start
    cfg = tmp_path / "term_config.json"
    cfg.write_text(json.dumps({"term_label": "测试学期", "term_start": "2026-09-16"}), encoding="utf-8")
    monkeypatch.setattr(academic_service, "_TERM_CONFIG_FILE", cfg)
    label, week, start_str = academic_service._load_term_config(date(2026, 9, 16))
    assert (label, week, start_str) == ("测试学期", 1, "2026-09-14")

    # schedule_store normalizes semester_start on save so a mid-week start date is still Week 1
    monkeypatch.setattr(user_paths, "DATA_DIR", tmp_path)
    schedule_store.save_courses(
        "alice",
        "测试学期",
        "2026-09-19",  # Saturday -> aligns to Monday 2026-09-14
        [{"name": "线性代数", "sessions": [{"weekday": 5, "weeks": [1], "start_time": "08:00", "end_time": "09:35"}]}],
        "2026-09-01T00:00:00Z",
    )
    saved = schedule_store.load_courses("alice")
    assert saved["semester_start"] == "2026-09-14"
    entries = schedule_store.today_entries("alice", date(2026, 9, 19), "2026-09-19")
    assert len(entries["timed"]) == 1 and entries["timed"][0]["title"] == "线性代数"


def test_canvas_date_only_ical_stays_all_day_in_apple_calendar():
    raw = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:date-only-uid
SUMMARY:Pure Date Homework
URL:https://canvas.example/courses/1/assignments/777#assignment_777
DTSTART;VALUE=DATE:20990710
END:VEVENT
BEGIN:VEVENT
UID:midnight-uid
SUMMARY:Exact Midnight Homework
URL:https://canvas.example/courses/1/assignments/778#assignment_778
DTSTART:20990710T160000Z
END:VEVENT
END:VCALENDAR
"""
    items = canvas_auth._parse_ical(raw)
    by_title = {item["title"]: item for item in items}

    pure = by_title["Pure Date Homework"]
    assert pure["due_date_only"] is True
    assert pure["due_ts"] == "2099-07-10"
    assert pure["due_str"] == "2099-07-10"

    midnight = by_title["Exact Midnight Homework"]
    assert midnight["due_date_only"] is False
    assert midnight["due_ts"] == "2099-07-11T00:00:00+08:00"
    assert midnight["due_str"] == "2099-07-10 23:59"

    ics = apple_calendar.build_calendar(
        "alice",
        [
            {"source": "Canvas", **pure},
            {"source": "Canvas", **midnight},
            {
                "source": "Canvas",
                "id": "legacy-date-only",
                "title": "Legacy Pure Date",
                "due_ts": "2099-07-12T00:00:00+08:00",
                "due_date_only": True,
            },
        ],
        now=datetime(2099, 7, 1, 8, 0, tzinfo=SHANGHAI_TZ),
    )
    events = {str(e["SUMMARY"]): e for e in Calendar.from_ical(ics).walk("VEVENT")}

    # Pure date stays all-day on 2099-07-10 (never pushed back to 2099-07-09)
    assert events["Pure Date Homework"].decoded("DTSTART") == date(2099, 7, 10)
    assert events["Pure Date Homework"].decoded("DTEND") == date(2099, 7, 11)
    assert not events["Pure Date Homework"].walk("VALARM")

    # Legacy due_date_only with 00:00:00 timestamp also stays all-day on 2099-07-12
    assert events["Legacy Pure Date"].decoded("DTSTART") == date(2099, 7, 12)
    assert events["Legacy Pure Date"].decoded("DTEND") == date(2099, 7, 13)

    # Exact midnight 2099-07-11T00:00:00+08:00 renders as 2099-07-10 23:59–00:00 marker
    assert events["Exact Midnight Homework"].decoded("DTSTART") == datetime(2099, 7, 10, 23, 59, tzinfo=SHANGHAI_TZ)
    assert events["Exact Midnight Homework"].decoded("DTEND") == datetime(2099, 7, 11, 0, 0, tzinfo=SHANGHAI_TZ)


def test_recurring_expand_math_jump_beyond_100_weeks_and_is_deferred(tmp_path, monkeypatch):
    monkeypatch.setattr(user_paths, "DATA_DIR", tmp_path)
    # 160 weeks before 2026-09-21 (~3+ years, well beyond old max_count=100)
    first_due = date(2026, 9, 21) - timedelta(weeks=160)
    series = recurring_todo_store.create_series("alice", {
        "title": "长期周报",
        "first_due_date": first_due.isoformat(),
        "interval_weeks": 1,
    })

    # Direct mathematical jump into September 2026
    sept_occs = recurring_todo_store.expand_occurrences(
        series,
        date(2026, 9, 1),
        date(2026, 9, 30),
        today_iso="2026-09-20",
    )
    assert [o["due_date"] for o in sept_occs] == [
        "2026-09-07",
        "2026-09-14",
        "2026-09-21",
        "2026-09-28",
    ]

    # Multi-segment rule jump: switch from weekly to biweekly starting 2025-01-06
    multi_series = {
        **series,
        "rule_segments": [
            {"effective_from": first_due.isoformat(), "interval_weeks": 1, "end_date": None},
            {"effective_from": "2025-01-06", "interval_weeks": 2, "end_date": None},
        ],
    }
    jumped = recurring_todo_store.expand_occurrences(
        multi_series,
        date(2026, 9, 1),
        date(2026, 9, 30),
        today_iso="2026-09-20",
    )
    full = [
        o for o in recurring_todo_store.expand_occurrences(
            multi_series,
            first_due,
            date(2026, 9, 30),
            today_iso="2026-09-20",
        )
        if "2026-09-01" <= o["due_date"] <= "2026-09-30"
    ]
    assert [o["due_date"] for o in jumped] == [o["due_date"] for o in full]
    assert len(jumped) == 2

    # Homepage selection still works when >100 earlier occurrences are completed
    completed_map = {
        (first_due + timedelta(weeks=i)).isoformat(): {"status": "completed"}
        for i in range(160)
    }
    completed_map["2026-09-21"] = {
        "status": "pending",
        "tracking_state": "snoozed",
        "snooze_until": "2026-09-20",
    }
    long_series = {**series, "occurrences": completed_map}

    # On 2026-09-19, snooze_until=2026-09-20 is in the future -> is_deferred=True
    item_before = recurring_todo_store.get_homepage_item_for_series(long_series, date(2026, 9, 19))
    assert item_before is not None
    assert item_before["due_date"] == "2026-09-21"
    assert item_before["is_deferred"] is True

    # On 2026-09-20, snooze_until=2026-09-20 is reached -> is_deferred=False
    item_on_day = recurring_todo_store.get_homepage_item_for_series(long_series, date(2026, 9, 20))
    assert item_on_day is not None
    assert item_on_day["due_date"] == "2026-09-21"
    assert item_on_day["is_deferred"] is False


def test_schedule_js_has_no_local_timezone_date_calls():
    schedule_js = (
        Path(__file__).resolve().parent.parent
        / "frontend"
        / "assets"
        / "js"
        / "features"
        / "schedule.js"
    ).read_text(encoding="utf-8")
    forbidden = (
        r"\.getDay\(",
        r"\.getFullYear\(",
        r"\.getMonth\(",
        r"\.getDate\(",
        r"\.getHours\(",
        r"\.getMinutes\(",
        r"\.setDate\(",
        r"\.setHours\(",
    )
    for pattern in forbidden:
        assert not re.search(pattern, schedule_js), f"Found local-timezone call {pattern} in schedule.js"
