"""Private Apple Calendar subscription token storage."""
import hmac
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from storage import locked_json_update, read_json_file
from time_semantics import SHANGHAI_TZ, now_shanghai, parse_due, to_shanghai
from user_paths import DATA_DIR, user_dir

CST = SHANGHAI_TZ


def _token_file(username: str) -> Path:
    return user_dir(username) / "apple_calendar.json"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_token(username: str) -> str:
    token = secrets.token_urlsafe(32)
    created_at = now_shanghai().isoformat()

    def replace_token(_data):
        return {"token_hash": _token_hash(token), "created_at": created_at}

    locked_json_update(_token_file(username), {}, replace_token)
    return token


def revoke_token(username: str) -> bool:
    path = _token_file(username)
    revoked = {"value": False}

    def remove_token(data):
        revoked["value"] = bool(data.pop("token_hash", None))
        data.pop("created_at", None)
        return data

    locked_json_update(path, {}, remove_token)
    return revoked["value"]


def subscription_status(username: str) -> dict:
    data = read_json_file(_token_file(username), {})
    if not isinstance(data, dict) or not data.get("token_hash"):
        return {"active": False, "created_at": None}
    created_at = data.get("created_at")
    return {
        "active": True,
        "created_at": str(created_at) if created_at else None,
    }


def username_for_token(token: str) -> str | None:
    if not token or not (DATA_DIR / "users").exists():
        return None
    for path in (DATA_DIR / "users").iterdir():
        if not path.is_dir():
            continue
        stored = read_json_file(path / "apple_calendar.json", {}).get("token_hash")
        if stored and hmac.compare_digest(stored, _token_hash(token)):
            return path.name
    return None


def _escape_ics(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold_ics_line(value: str) -> str:
    """Fold at 75 UTF-8 octets, including the continuation space (RFC 5545)."""
    lines = []
    line = ""
    octets = 0
    for char in value:
        size = len(char.encode("utf-8"))
        if octets + size > 75:
            lines.append(line)
            line, octets = " ", 1
        line += char
        octets += size
    lines.append(line)
    return "\r\n".join(lines)


def _description(item: dict) -> str | None:
    if item.get("description"):
        return str(item["description"])
    parts = [str(item.get("source") or "")]
    if item.get("course"):
        parts.append(str(item["course"]))
    if item.get("url"):
        parts.append(str(item["url"]))
    return "\n".join(part for part in parts if part) or None


SOURCE_CATEGORIES = {
    "course": ("Course", "#2563EB"),
    "canvas": ("Assignment", "#DC2626"),
    "haoke": ("Assignment", "#DC2626"),
    "zhixuemeng": ("Assignment", "#DC2626"),
    "zhihuishu": ("Assignment", "#DC2626"),
    "ketangpai": ("Assignment", "#DC2626"),
    "tongjioj": ("Assignment", "#DC2626"),
    "custom": ("Assignment", "#DC2626"),
    "project": ("Project", "#EA580C"),
    "track": ("Project", "#EA580C"),
    "schedule": ("Schedule", "#059669"),
}


def _calendar_credibility_desc(credibility: dict | None, category: str = "all") -> str | None:
    if not isinstance(credibility, dict) or category not in ("all", "assignments"):
        return None
    evaluation = credibility.get("evaluation") if isinstance(credibility.get("evaluation"), dict) else credibility
    if not isinstance(evaluation, dict):
        return None
    ineligible = list(credibility.get("ineligible_sources") or [])
    issues = list(evaluation.get("issues") or [])
    if evaluation.get("has_unconfirmed") or ineligible:
        parts = [str(issue["message"]) for issue in issues if isinstance(issue, dict) and issue.get("message")]
        covered = {issue.get("platform") for issue in issues if isinstance(issue, dict)}
        if ineligible:
            import sync_credibility

            for src in ineligible:
                if src not in covered:
                    label = sync_credibility.PLATFORM_LABELS.get(src, src)
                    parts.append(f"{label}暂未纳入日历")
        if parts:
            return "部分平台尚未确认：" + "；".join(dict.fromkeys(parts))
    if evaluation.get("configured_sources"):
        return "所有已连接平台均已完整同步"
    return "Canvas Dashboard 日历订阅"


def build_calendar(
    username: str,
    items: list[dict],
    now: datetime,
    cal_name: str | None = None,
    cal_color: str | None = None,
    *,
    credibility: dict | None = None,
    category: str = "all",
) -> str:
    del username
    now_utc = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Canvas Dashboard//Apple Calendar//EN",
        "CALSCALE:GREGORIAN",
        # Polling hints, not a promise that the receiving client will refresh.
        "REFRESH-INTERVAL;VALUE=DURATION:PT15M",
        "X-PUBLISHED-TTL:PT15M",
    ]
    resolved_calname = cal_name or "Canvas Dashboard"
    lines.append(f"X-WR-CALNAME:{_escape_ics(resolved_calname)}")
    lines.append(f"NAME:{_escape_ics(resolved_calname)}")
    cal_desc = _calendar_credibility_desc(credibility, category=category)
    if cal_desc:
        lines.append(f"X-WR-CALDESC:{_escape_ics(cal_desc)}")
    if cal_color:
        lines.append(f"X-APPLE-CALENDAR-COLOR:{cal_color}")

    for item in items:
        if item.get("done"):
            continue
        source = str(item.get("source") or "task").lower()
        item_id = str(item.get("id") or "unknown")
        explicit_uid = str(item.get("uid") or "").replace("\r", "").replace("\n", "")
        event_uid = explicit_uid or f"{source}-{item_id}@canvas-dashboard"
        event_lines = [
            "BEGIN:VEVENT",
            f"UID:{event_uid}",
            f"DTSTAMP:{now_utc}",
        ]
        cat_info = SOURCE_CATEGORIES.get(source, ("Other", None))
        item_category = item.get("category") or cat_info[0]
        item_color = item.get("color") or cat_info[1]
        if item_category:
            event_lines.append(f"CATEGORIES:{_escape_ics(item_category)}")
        if item_color:
            event_lines.append(f"COLOR:{item_color}")
        start_dt = item.get("start_dt")
        end_dt = item.get("end_dt")
        due_ts = item.get("due_ts")
        due_date = item.get("due_date")
        due_date_only = bool(item.get("due_date_only"))
        deadline_at = None
        if start_dt:
            try:
                if isinstance(start_dt, str):
                    start_at = datetime.fromisoformat(start_dt.replace("Z", "+00:00"))
                else:
                    start_at = start_dt
                start_at = to_shanghai(start_at)
                if end_dt:
                    if isinstance(end_dt, str):
                        end_at = datetime.fromisoformat(end_dt.replace("Z", "+00:00"))
                    else:
                        end_at = end_dt
                    end_at = to_shanghai(end_at)
                else:
                    end_at = start_at + timedelta(hours=1)
            except (ValueError, TypeError):
                continue
            event_lines.extend([
                f"DTSTART;TZID=Asia/Shanghai:{start_at.strftime('%Y%m%dT%H%M%S')}",
                f"DTEND;TZID=Asia/Shanghai:{end_at.strftime('%Y%m%dT%H%M%S')}",
            ])
        else:
            if due_ts is not None:
                spec = parse_due(due_ts, kind_hint="date_only" if due_date_only else None)
            elif due_date is not None:
                spec = parse_due(due_date, kind_hint="date_only")
            else:
                continue

            if spec.kind == "date_only" and spec.due_day is not None:
                due_day = spec.due_day
                event_lines.extend([
                    f"DTSTART;VALUE=DATE:{due_day.strftime('%Y%m%d')}",
                    f"DTEND;VALUE=DATE:{(due_day + timedelta(days=1)).strftime('%Y%m%d')}",
                ])
            elif spec.kind == "exact_dt" and spec.effective_dt is not None:
                deadline_at = spec.original_dt or spec.effective_dt
                # DTEND is exclusive: ending at midnight belongs to the previous day.
                marker_end = deadline_at.replace(second=0, microsecond=0)
                marker_start = marker_end - timedelta(minutes=1)
                event_lines.extend([
                    f"DTSTART;TZID=Asia/Shanghai:{marker_start.strftime('%Y%m%dT%H%M%S')}",
                    f"DTEND;TZID=Asia/Shanghai:{marker_end.strftime('%Y%m%dT%H%M%S')}",
                    "TRANSP:TRANSPARENT",
                ])
            else:
                continue

        event_lines.append(f"SUMMARY:{_escape_ics(str(item.get('title') or 'Untitled task'))}")
        if item.get("location"):
            event_lines.append(f"LOCATION:{_escape_ics(str(item['location']))}")
        description = _description(item)
        if deadline_at is not None:
            deadline_note = (
                f"截止时间：{deadline_at.strftime('%Y-%m-%d %H:%M:%S')}（上海时间）\n"
                "日历显示为截止前一分钟，提醒设在截止前一小时。"
            )
            description = f"{deadline_note}\n{description}" if description else deadline_note
        sync_warning = item.get("_sync_warning")
        if sync_warning:
            warning_line = f"同步提醒：{sync_warning}"
            description = f"{description}\n{warning_line}" if description else warning_line
        if description:
            event_lines.append(f"DESCRIPTION:{_escape_ics(description)}")
        if deadline_at is not None:
            # Absolute UTC keeps the alarm tied to the real deadline, including seconds.
            alarm_at = (deadline_at - timedelta(hours=1)).astimezone(timezone.utc)
            event_lines.extend([
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"TRIGGER;VALUE=DATE-TIME:{alarm_at.strftime('%Y%m%dT%H%M%SZ')}",
                f"DESCRIPTION:{_escape_ics('一小时后截止：' + str(item.get('title') or 'Untitled task'))}",
                "END:VALARM",
            ])
        event_lines.append("END:VEVENT")
        lines.extend(event_lines)
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_ics_line(line) for line in lines) + "\r\n"
