"""Persistent per-user subtasks for imported platform assignments."""
from datetime import datetime, timezone
from action_contract import normalize_subtasks
from storage import locked_json_update, read_json_file
from user_paths import user_dir

SUPPORTED_SOURCES = frozenset({"canvas", "haoke", "zhixuemeng", "zhihuishu", "ketangpai", "tongjioj"})
DEFAULT_SUBTASKS = {}


def _path(username: str):
    return user_dir(username) / "external_subtasks.json"


def _key(source: str, item_id) -> str:
    if source not in SUPPORTED_SOURCES:
        raise ValueError(f"unsupported external subtask source: {source}")
    item_id_str = str(item_id).strip()
    if not item_id_str:
        raise ValueError("item id is required for external subtask")
    return f"{source}:{item_id_str}"


def subtask_reader(username: str):
    """Read one account snapshot for the duration of a single projection."""
    records = read_json_file(_path(username), DEFAULT_SUBTASKS)
    aliases = None

    def lookup(source: str, item_id) -> list:
        nonlocal aliases
        k = _key(source, item_id)
        if source == "canvas" and k not in records:
            from canvas_auth import load_item_aliases, resolve_item_id
            if aliases is None:
                aliases = load_item_aliases(username)
            k = _key(source, resolve_item_id(username, item_id, aliases=aliases))
        return list(records.get(k, {}).get("subtasks", []))

    return lookup


def load_subtasks(username: str, source: str, item_id) -> list:
    return subtask_reader(username)(source, item_id)


def save_subtasks(username: str, source: str, item_id, subtasks: list) -> list:
    """Atomically save subtasks for a specific platform item."""
    validated_subtasks = normalize_subtasks(subtasks)

    if source == "canvas":
        from canvas_auth import resolve_item_id
        item_id = resolve_item_id(username, item_id)
    k = _key(source, item_id)

    def update_fn(records: dict) -> dict:
        records[k] = {
            "subtasks": validated_subtasks,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        return records

    updated = locked_json_update(_path(username), DEFAULT_SUBTASKS, update_fn)
    return list(updated.get(k, {}).get("subtasks", []))


def clear_source(username: str, source: str) -> None:
    path = _path(username)
    if source not in SUPPORTED_SOURCES:
        raise ValueError(f"unsupported external subtask source: {source}")
    prefix = f"{source}:"
    if path.exists():
        locked_json_update(path, DEFAULT_SUBTASKS, lambda records: {
            key: value for key, value in records.items() if not key.startswith(prefix)
        })


def attach_subtasks(username: str, source: str, payload):
    """Attach stored subtasks into platform API response items."""
    records = read_json_file(_path(username), DEFAULT_SUBTASKS)
    if isinstance(payload, dict):
        result = dict(payload)
        for list_key in ("data", "items"):
            if list_key in result and isinstance(result[list_key], list):
                result[list_key] = [
                    {
                        **item,
                        "subtasks": list(
                            records.get(_key(source, item.get("id")), {}).get("subtasks", [])
                        ),
                    }
                    if isinstance(item, dict)
                    else item
                    for item in result[list_key]
                ]
        return result
    elif isinstance(payload, list):
        return [
            {
                **item,
                "subtasks": list(
                    records.get(_key(source, item.get("id")), {}).get("subtasks", [])
                ),
            }
            if isinstance(item, dict)
            else item
            for item in payload
        ]
    return payload
