"""Shared validation for human and Agent writes; stored legacy text stays intact."""
from datetime import date
import hashlib
import json
from task_state import resolve_task_state
from time_semantics import SHANGHAI_TZ as CST

TRACKING_STATES = ("active", "snoozed", "someday")


class ActionValidationError(ValueError):
    pass


class ActionConflictError(ValueError):
    pass


def short_title(value):
    if not isinstance(value, str) or not value.strip():
        raise ActionValidationError("请填写简短的事项标题")
    value = value.strip()
    if len(value) > 40 or "\n" in value:
        raise ActionValidationError("标题最多 40 字；步骤、材料和背景请放入详情 details")
    return value


def action_fields(data):
    """Validate only supplied fields so partial updates cannot clear other values."""
    result = {}
    for field, limit in (("details", 12000), ("materials", 20000)):
        if field in data:
            value = data[field]
            if not isinstance(value, str) or len(value) > limit:
                raise ActionValidationError(f"{field} 必须是最多 {limit} 字的文本")
            result[field] = value if field == "materials" else value.strip()
    if "commitment" in data:
        if data["commitment"] not in ("obligation", "growth"):
            raise ActionValidationError("commitment 请选择 obligation（责任）或 growth（成长）")
        result["commitment"] = data["commitment"]
    for field in ("due_date", "planned_on"):
        if field in data:
            value = data[field]
            try:
                result[field] = date.fromisoformat(value).isoformat() if value else None
            except (TypeError, ValueError):
                raise ActionValidationError(f"{field} 请使用 YYYY-MM-DD；未知日期请留空") from None
    if "estimate_minutes" in data:
        value = data["estimate_minutes"]
        if value is not None and (type(value) is not int or not 1 <= value <= 1440):
            raise ActionValidationError("预计时长请填写 1–1440 分钟，或留空")
        result["estimate_minutes"] = value
    if "subtasks" in data:
        result["subtasks"] = normalize_subtasks(data["subtasks"])
    if "highlighted" in data:
        if type(data["highlighted"]) is not bool:
            raise ActionValidationError("星标必须是布尔值")
        result["highlighted"] = data["highlighted"]
    for field in ("request_id", "expected_updated_at"):
        if field in data:
            value = data[field]
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ActionValidationError(f"{field} 必须是非空短文本")
            result[field] = value.strip()
    if "tracking_state" in data:
        value = data["tracking_state"]
        if value not in TRACKING_STATES:
            raise ActionValidationError("tracking_state 请选择 active、snoozed 或 someday")
        result["tracking_state"] = value
    if "snooze_until" in data:
        value = data["snooze_until"]
        try:
            result["snooze_until"] = date.fromisoformat(value).isoformat() if value else None
        except (TypeError, ValueError):
            raise ActionValidationError("snooze_until 请使用 YYYY-MM-DD；未知日期请留空") from None
    if result.get("tracking_state") == "snoozed" and "snooze_until" in result and not result["snooze_until"]:
        raise ActionValidationError("暂缓状态需要指定 snooze_until（YYYY-MM-DD）")
    if "review" in data:
        if type(data["review"]) is not bool:
            raise ActionValidationError("review 必须是布尔值")
        result["review"] = data["review"]
    for field in ("tag_id", "track_id"):
        if field in data:
            value = data[field]
            if value is not None and (type(value) is not int or value < 1):
                raise ActionValidationError(f"{field} 必须是正整数或 null")
            result[field] = value
    return result


def is_deferred(tracking_state, snooze_until, today_iso=None):
    """Return True if a task is someday or snoozed beyond today (CST)."""
    return resolve_task_state(
        tracking_state=tracking_state, snooze_until=snooze_until, today_iso=today_iso,
    ).is_deferred


def apply_tracking_fields(target, changes, now_iso):
    """Apply tracking_state, snooze_until, and review changes with consistency checks."""
    has_state = "tracking_state" in changes
    has_snooze = "snooze_until" in changes
    if has_state or has_snooze:
        if has_state:
            new_state = changes["tracking_state"]
            if new_state in ("active", "someday"):
                new_snooze = None
            else:
                new_snooze = changes["snooze_until"] if has_snooze else target.get("snooze_until")
        else:
            new_snooze = changes["snooze_until"]
            new_state = target.get("tracking_state") or "active"
            if new_snooze and new_state != "snoozed":
                new_state = "snoozed"
        if new_state == "snoozed" and not new_snooze:
            raise ActionValidationError("暂缓状态需要指定 snooze_until（YYYY-MM-DD）")
        target["tracking_state"] = new_state
        target["snooze_until"] = new_snooze
    else:
        target.setdefault("tracking_state", "active")
        target.setdefault("snooze_until", None)
    if changes.get("review") is True:
        target["last_reviewed_at"] = now_iso
    else:
        target.setdefault("last_reviewed_at", None)
    return target


def normalize_subtasks(items):
    if not isinstance(items, list):
        raise ActionValidationError("子步骤必须为列表")
    normalized = []
    ids = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise ActionValidationError("子步骤需要文字说明")
        text = item["text"].strip()
        if not text or len(text) > 1000:
            raise ActionValidationError("子步骤文字须为 1–1000 字")
        item_id = item.get("id")
        if item_id is None:
            item_id = max(ids, default=0) + 1
        if type(item_id) is not int or item_id < 0 or item_id in ids:
            raise ActionValidationError("子步骤编号无效或重复")
        ids.add(item_id)
        try:
            due = date.fromisoformat(item["due_date"]).isoformat() if item.get("due_date") else None
        except (TypeError, ValueError):
            raise ActionValidationError("子步骤截止日期请使用 YYYY-MM-DD") from None
        done = item.get("done", False)
        if type(done) is not bool:
            raise ActionValidationError("子步骤完成状态必须为布尔值")
        normalized.append({**item, "id": item_id, "text": text, "due_date": due, "done": done})
    return normalized


def migrate_plan(item):
    """Keep an older planning date as a note alongside the task's real deadline."""
    old_day = item.pop("planned_on", None)
    if old_day:
        note = f"原计划日期：{old_day}"
        details = item.get("details") or ""
        if note not in details.splitlines():
            item["details"] = f"{details}\n\n{note}" if details else note
    item.pop("commitment", None)
    item.pop("missed_plan", None)
    return item


def fingerprint(payload):
    value = {k: v for k, v in payload.items() if k not in ("request_id", "expected_updated_at")}
    if value.get("action_ref"):
        value.pop("title", None)  # A linked title may change between a write and its retry.
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def custom_action_ref(todo):
    """Preserve the creation token used by existing links and older clients."""
    token = fingerprint({"created_at": todo.get("created_at")})[:12]
    return f"custom:{todo['id']}:{token}"


def platform_action_ref(source, item_id):
    value = str(item_id)
    prefix = f"{source}:"
    return value if value.startswith(prefix) else prefix + value


def recurring_action_ref(series_id, original_due_date):
    return f"recurring:{series_id}:{original_due_date}"


def replay(items, payload):
    request_id = payload.get("request_id")
    if request_id:
        item = next((item for item in items if item.get("request_id") == request_id), None)
        if item:
            if item.get("request_fingerprint") != fingerprint(payload):
                raise ActionConflictError("此 request_id 已用于不同内容；请读取已保存事项或使用新的请求标识")
            return item
    return None


def check_version(item, changes):
    expected = changes.get("expected_updated_at")
    if expected and item.get("updated_at") != expected:
        raise ActionConflictError("事项已被修改，请重新读取详情后再提交")
