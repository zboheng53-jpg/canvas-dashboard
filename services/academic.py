"""Academic term and holiday data."""
import logging
import settings
from datetime import date, datetime, timedelta
from storage import read_json_file
from time_semantics import (
    SHANGHAI_TZ,
    compute_week_num,
    normalize_semester_monday,
    now_shanghai,
)
from user_paths import DATA_DIR

logger = logging.getLogger(__name__)

CST = SHANGHAI_TZ

TERM_START = datetime.combine(settings.TERM_START_DATE, datetime.min.time(), tzinfo=SHANGHAI_TZ)


TERM_LABEL = settings.TERM_LABEL


_TERM_CONFIG_FILE = DATA_DIR / "term_config.json"


def _compute_week_num(target_date, semester_start_date):
    """Compute current week number given a semester start date.
    Week 1 starts on the Monday containing or following the semester start date.
    """
    return compute_week_num(target_date, semester_start_date)


def _load_term_config(target_date=None):
    """Load term config and compute (term_label, week_num, semester_start_str) for target_date."""
    if target_date is None:
        target_date = now_shanghai().date()

    data = read_json_file(_TERM_CONFIG_FILE, {})
    semesters = data.get("semesters")

    if isinstance(semesters, list) and len(semesters) > 0:
        parsed_semesters = []
        for s in semesters:
            if not isinstance(s, dict):
                continue
            raw_start = s.get("start_date") or s.get("term_start")
            label = s.get("term_label") or s.get("term")
            weeks = s.get("weeks", 20)
            if raw_start and label:
                try:
                    start_monday = normalize_semester_monday(raw_start)
                    parsed_semesters.append({
                        "label": label,
                        "start_monday": start_monday,
                        "weeks": weeks,
                    })
                except (TypeError, ValueError):
                    pass

        if parsed_semesters:
            parsed_semesters.sort(key=lambda item: item["start_monday"])

            # Check if target_date falls within any configured semester
            for sem in parsed_semesters:
                end_sunday = sem["start_monday"] + timedelta(weeks=sem["weeks"]) - timedelta(days=1)
                if sem["start_monday"] <= target_date <= end_sunday:
                    week_num = compute_week_num(target_date, sem["start_monday"])
                    return sem["label"], week_num, sem["start_monday"].isoformat()

            # Dates before the first configured semester belong to its
            # preparation period (第 0 周).
            if target_date < parsed_semesters[0]["start_monday"]:
                first = parsed_semesters[0]
                return first["label"], 0, first["start_monday"].isoformat()

            # A break immediately before a configured semester is its
            # preparation period (第 0 周), following Tongji's calendar wording.
            for i in range(len(parsed_semesters) - 1):
                prev_sem = parsed_semesters[i]
                next_sem = parsed_semesters[i + 1]
                prev_end = prev_sem["start_monday"] + timedelta(weeks=prev_sem["weeks"]) - timedelta(days=1)
                if prev_end < target_date < next_sem["start_monday"]:
                    return next_sem["label"], 0, next_sem["start_monday"].isoformat()

            # If after last semester
            last = parsed_semesters[-1]
            week_num = compute_week_num(target_date, last["start_monday"])
            return last["label"], week_num, last["start_monday"].isoformat()

    # Fallback to single term_config or settings default
    label = data.get("term_label") or data.get("term") or TERM_LABEL
    start_raw = data.get("term_start") or data.get("semester_start")
    if start_raw:
        try:
            start_monday = normalize_semester_monday(start_raw)
            return label, compute_week_num(target_date, start_monday), start_monday.isoformat()
        except (TypeError, ValueError):
            logger.warning("Invalid term config start date: %r", start_raw)

    default_monday = normalize_semester_monday(TERM_START.date())
    return TERM_LABEL, compute_week_num(target_date, default_monday), default_monday.isoformat()


def get_term_info(now=None):
    """Return (term_label, week_num, semester_start_str).
    Uses offline calendar configuration to compute active term and week number.
    """
    return _load_term_config(now_shanghai(now).date())


_HOLIDAY_CACHE_FILE = DATA_DIR / "holiday_cache.json"

_WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _read_holiday_cache():
    data = read_json_file(_HOLIDAY_CACHE_FILE, {})
    return data if isinstance(data, dict) else {}


def _get_holidays():
    """Only read local holiday data; ordinary pages never create CDP browser tabs."""
    holidays = _read_holiday_cache().get("holidays", [])
    return holidays if isinstance(holidays, list) else []


def _get_makeups():
    """Read optional statutory makeup workday mappings from local holiday cache."""
    makeups = _read_holiday_cache().get("makeups", [])
    return makeups if isinstance(makeups, list) else []


def _coerce_target_date(target=None):
    if target is None:
        return now_shanghai().date()
    if isinstance(target, datetime):
        return now_shanghai(target).date()
    if isinstance(target, date):
        return target
    if isinstance(target, str):
        return date.fromisoformat(target.strip()[:10])
    raise TypeError(f"Unsupported date value: {target!r}")


def get_day_calendar_status(target=None):
    """Return statutory holiday and makeup-class status for a specific date."""
    target_date = _coerce_target_date(target)
    target_iso = target_date.isoformat()
    result = {
        "date": target_iso,
        "weekday": target_date.weekday(),
        "is_holiday": False,
        "holiday_name": "",
        "is_makeup_workday": False,
        "makeup_name": "",
        "follows_weekday": None,
        "follows_date": None,
        "classes_suspended": False,
        "calendar_note": "",
    }

    for entry in _get_holidays():
        if not isinstance(entry, dict):
            continue
        try:
            begin = date.fromisoformat(str(entry["begin_day"]))
            end = date.fromisoformat(str(entry["end_day"]))
        except (KeyError, TypeError, ValueError):
            continue
        if begin <= target_date <= end:
            name = str(entry.get("name") or "").strip()
            suspended = bool(entry.get("classes_suspended", True))
            note = (
                f"{name}假期（常规课停课）"
                if name and suspended
                else (f"{name}假期" if name else ("法定假期（常规课停课）" if suspended else "法定假期"))
            )
            result.update({
                "is_holiday": True,
                "holiday_name": name,
                "classes_suspended": suspended,
                "calendar_note": note,
            })
            return result

    for entry in _get_makeups():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("date") or "").strip() != target_iso:
            continue
        name = str(entry.get("name") or "").strip()
        raw_weekday = entry.get("follows_weekday")
        follows_weekday = raw_weekday if isinstance(raw_weekday, int) and not isinstance(raw_weekday, bool) and 0 <= raw_weekday <= 6 else None
        raw_follows_date = entry.get("follows_date")
        follows_date = None
        if isinstance(raw_follows_date, str) and raw_follows_date.strip():
            try:
                parsed = date.fromisoformat(raw_follows_date.strip())
                follows_date = parsed.isoformat()
                if follows_weekday is None:
                    follows_weekday = parsed.weekday()
            except ValueError:
                follows_date = None
        if name:
            note = name
        elif follows_weekday is not None:
            note = f"调休补课（按{_WEEKDAY_LABELS[follows_weekday]}课表）"
        else:
            note = "调休补班/补课日"
        result.update({
            "is_makeup_workday": True,
            "makeup_name": name,
            "follows_weekday": follows_weekday,
            "follows_date": follows_date,
            "calendar_note": note,
        })
        return result

    return result


def _check_today_holiday(now):
    """Check if today is a holiday. Returns (is_holiday, holiday_name)."""
    status = get_day_calendar_status(now)
    return status["is_holiday"], status["holiday_name"]

