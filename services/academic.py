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


def _get_holidays():
    """Only read local holiday data; ordinary pages never create CDP browser tabs."""
    data = read_json_file(_HOLIDAY_CACHE_FILE, {})
    return data.get("holidays", []) if isinstance(data, dict) else []


def _check_today_holiday(now):
    """Check if today is a holiday. Returns (is_holiday, holiday_name)."""
    today = now_shanghai(now).date()
    holidays = _get_holidays()
    for h in holidays:
        begin = date.fromisoformat(h["begin_day"])
        end = date.fromisoformat(h["end_day"])
        if begin <= today <= end:
            return True, h["name"]
    return False, ""

