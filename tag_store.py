"""Per-user custom tag registry stored in custom_tags.json."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import unicodedata

from action_contract import ActionConflictError, ActionValidationError
from storage import locked_json_update, read_json_file
import user_paths

CST = timezone(timedelta(hours=8))
ALLOWED_COLORS = ("slate", "blue", "indigo", "emerald", "amber", "rose", "violet", "teal", "orange", "pink")
AUTO_COLOR_ORDER = ("indigo", "emerald", "blue", "amber", "rose", "violet", "teal", "orange", "pink", "slate")
DEFAULT_COLOR = "indigo"


def _pick_next_color(existing_tags: list[dict]) -> str:
    counts = {c: 0 for c in AUTO_COLOR_ORDER}
    for tag in existing_tags:
        c = tag.get("color")
        if c in counts:
            counts[c] += 1
    return min(AUTO_COLOR_ORDER, key=lambda c: (counts[c], AUTO_COLOR_ORDER.index(c)))


def _file(username: str):
    return user_paths.user_dir(username) / "custom_tags.json"


def _empty_store() -> dict:
    return {"next_id": 1, "tags": []}


def _now_iso() -> str:
    return datetime.now(CST).isoformat()


def _emit_ledger(username: str, action: str, entity_id: int, payload: dict | None, actor: str = "web") -> None:
    try:
        import agent_ledger

        emit = getattr(agent_ledger, "record_entity_event", None)
        if emit:
            emit(username, "tag", action, entity_id, payload, actor=actor)
    except Exception:
        pass


def normalize_tag_key(name: str) -> str:
    """Return canonical NFKC case-folded comparison key for tag uniqueness."""
    return unicodedata.normalize("NFKC", name.strip()).casefold()


def validate_tag_name(name) -> str:
    if not isinstance(name, str):
        raise ActionValidationError("标签名称必须是文本")
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 24 or "\n" in cleaned or "\r" in cleaned:
        raise ActionValidationError("标签名称须为 1–24 个字且不能换行")
    return cleaned


def validate_tag_color(color) -> str:
    if color is None:
        return DEFAULT_COLOR
    if not isinstance(color, str) or color not in ALLOWED_COLORS:
        raise ActionValidationError(f"标签颜色必须是以下之一：{', '.join(ALLOWED_COLORS)}")
    return color


def _int(value, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _normalize_store(raw) -> dict:
    if not isinstance(raw, dict):
        raw = {}
    tags = []
    seen_ids = set()
    seen_keys = set()
    now = _now_iso()
    for idx, item in enumerate(raw.get("tags") or []):
        if not isinstance(item, dict):
            continue
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name.strip()[:24]
        key = normalize_tag_key(name)
        if key in seen_keys:
            continue
        tag_id = _int(item.get("id"), 0)
        if tag_id < 1 or tag_id in seen_ids:
            tag_id = max(seen_ids, default=0) + 1
        color = item.get("color") if item.get("color") in ALLOWED_COLORS else DEFAULT_COLOR
        created_at = item.get("created_at") or now
        updated_at = item.get("updated_at") or created_at
        seen_ids.add(tag_id)
        seen_keys.add(key)
        tags.append({
            "id": tag_id,
            "name": name,
            "color": color,
            "sort_order": _int(item.get("sort_order"), idx),
            "created_at": created_at,
            "updated_at": updated_at,
        })
    next_id = max(_int(raw.get("next_id"), 1), max(seen_ids, default=0) + 1)
    tags.sort(key=lambda tag: (tag["sort_order"], tag["id"]))
    return {"next_id": next_id, "tags": tags}


def load_tags(username: str) -> list[dict]:
    store = _normalize_store(read_json_file(_file(username), _empty_store()))
    return copy.deepcopy(store["tags"])


def tag_map(username: str) -> dict[int, dict]:
    return {tag["id"]: tag for tag in load_tags(username)}


def get_tag(username: str, tag_id) -> dict | None:
    if isinstance(tag_id, bool) or not isinstance(tag_id, int) or tag_id < 1:
        return None
    for tag in load_tags(username):
        if tag["id"] == tag_id:
            return tag
    return None


def find_tag_by_name(username: str, name: str) -> dict | None:
    if not isinstance(name, str) or not name.strip():
        return None
    key = normalize_tag_key(name)
    for tag in load_tags(username):
        if normalize_tag_key(tag["name"]) == key:
            return tag
    return None


def create_tag(username: str, name: str, color: str | None = None, *, actor: str = "web") -> dict:
    clean_name = validate_tag_name(name)
    explicit_color = validate_tag_color(color) if color is not None else None
    target_key = normalize_tag_key(clean_name)
    created: dict = {}

    def apply(raw):
        store = _normalize_store(raw)
        for existing in store["tags"]:
            if normalize_tag_key(existing["name"]) == target_key:
                raise ActionConflictError("标签名称已存在")
        now = _now_iso()
        tag_id = store["next_id"]
        next_order = max((tag["sort_order"] for tag in store["tags"]), default=-1) + 1
        tag = {
            "id": tag_id,
            "name": clean_name,
            "color": explicit_color or _pick_next_color(store["tags"]),
            "sort_order": next_order,
            "created_at": now,
            "updated_at": now,
        }
        store["tags"].append(tag)
        store["next_id"] = tag_id + 1
        created.update(tag)
        return store

    locked_json_update(_file(username), _empty_store(), apply)
    _emit_ledger(username, "created", created["id"], created, actor=actor)
    return copy.deepcopy(created)


def get_or_create_tag(username: str, name: str, color: str | None = None, *, actor: str = "web") -> dict:
    clean_name = validate_tag_name(name)
    explicit_color = validate_tag_color(color) if color is not None else None
    target_key = normalize_tag_key(clean_name)
    result: dict = {"tag": None, "created": False}

    def apply(raw):
        store = _normalize_store(raw)
        for existing in store["tags"]:
            if normalize_tag_key(existing["name"]) == target_key:
                result["tag"] = dict(existing)
                return store
        now = _now_iso()
        tag_id = store["next_id"]
        next_order = max((tag["sort_order"] for tag in store["tags"]), default=-1) + 1
        tag = {
            "id": tag_id,
            "name": clean_name,
            "color": explicit_color or _pick_next_color(store["tags"]),
            "sort_order": next_order,
            "created_at": now,
            "updated_at": now,
        }
        store["tags"].append(tag)
        store["next_id"] = tag_id + 1
        result["tag"] = dict(tag)
        result["created"] = True
        return store

    locked_json_update(_file(username), _empty_store(), apply)
    if result["created"]:
        _emit_ledger(username, "created", result["tag"]["id"], result["tag"], actor=actor)
    return copy.deepcopy(result["tag"])


def rename_tag(
    username: str,
    tag_id: int,
    name: str | None = None,
    color: str | None = None,
    *,
    actor: str = "web",
) -> dict | None:
    if isinstance(tag_id, bool) or not isinstance(tag_id, int) or tag_id < 1:
        return None
    if name is None and color is None:
        raise ActionValidationError("请提供要更新的标签名称或颜色")
    clean_name = validate_tag_name(name) if name is not None else None
    clean_color = validate_tag_color(color) if color is not None else None
    target_key = normalize_tag_key(clean_name) if clean_name is not None else None
    updated: dict = {"tag": None}

    def apply(raw):
        store = _normalize_store(raw)
        target = next((tag for tag in store["tags"] if tag["id"] == tag_id), None)
        if target is None:
            return store
        if target_key is not None:
            for other in store["tags"]:
                if other["id"] != tag_id and normalize_tag_key(other["name"]) == target_key:
                    raise ActionConflictError("标签名称已存在")
            target["name"] = clean_name
        if clean_color is not None:
            target["color"] = clean_color
        target["updated_at"] = _now_iso()
        updated["tag"] = dict(target)
        return store

    locked_json_update(_file(username), _empty_store(), apply)
    if updated["tag"] is None:
        return None
    _emit_ledger(username, "updated", tag_id, updated["tag"], actor=actor)
    return copy.deepcopy(updated["tag"])


def _clear_tag_references(username: str, tag_id: int) -> None:
    now = _now_iso()
    user_root = user_paths.user_dir(username)

    todos_path = user_root / "custom_todos.json"
    if todos_path.exists():
        def clear_custom(todos):
            if not isinstance(todos, list):
                return todos
            for todo in todos:
                if isinstance(todo, dict) and todo.get("tag_id") == tag_id:
                    todo["tag_id"] = None
                    todo["updated_at"] = now
            return todos

        locked_json_update(todos_path, [], clear_custom)

    recurring_path = user_root / "recurring_todos.json"
    if recurring_path.exists():
        def clear_recurring(store):
            if not isinstance(store, dict):
                return store
            for series in store.get("series") or []:
                if isinstance(series, dict) and series.get("tag_id") == tag_id:
                    series["tag_id"] = None
                    series["updated_at"] = now
            return store

        locked_json_update(recurring_path, {"version": 1, "next_series_id": 1, "series": []}, clear_recurring)


def delete_tag(username: str, tag_id: int, *, actor: str = "web") -> bool:
    if isinstance(tag_id, bool) or not isinstance(tag_id, int) or tag_id < 1:
        return False
    deleted: dict = {"tag": None}

    def apply(raw):
        store = _normalize_store(raw)
        remaining = []
        for tag in store["tags"]:
            if tag["id"] == tag_id:
                deleted["tag"] = dict(tag)
            else:
                remaining.append(tag)
        store["tags"] = remaining
        return store

    locked_json_update(_file(username), _empty_store(), apply)
    if deleted["tag"] is None:
        return False
    _clear_tag_references(username, tag_id)
    _emit_ledger(username, "deleted", tag_id, {"id": tag_id, "name": deleted["tag"]["name"]}, actor=actor)
    return True
