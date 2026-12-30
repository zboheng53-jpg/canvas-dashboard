"""Per-user custom tag registry stored in custom_tags.json."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import inspect
import unicodedata

from action_contract import ActionConflictError, ActionValidationError
from storage import locked_json_update, read_json_file
import tx_wal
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


def _next_monotonic_iso(prev_values, now_iso: str) -> str:
    if isinstance(prev_values, str) or prev_values is None:
        raw_prevs = [prev_values] if prev_values else []
    else:
        raw_prevs = [v for v in prev_values if isinstance(v, str) and v.strip()]
    if not raw_prevs:
        return now_iso
    prev_set = set(raw_prevs)
    use_z = now_iso.endswith("Z")
    now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=CST)
    max_prev_dt = None
    for raw in raw_prevs:
        try:
            text = raw.strip()
            if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
                dt = datetime.fromisoformat(f"{text}T00:00:00+08:00")
            else:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=now_dt.tzinfo)
            if max_prev_dt is None or dt > max_prev_dt:
                max_prev_dt = dt
        except (TypeError, ValueError):
            continue
    if (max_prev_dt is None or now_dt > max_prev_dt) and now_iso not in prev_set:
        return now_iso
    candidate_dt = (
        max_prev_dt.astimezone(now_dt.tzinfo) + timedelta(microseconds=1)
        if max_prev_dt is not None and now_dt <= max_prev_dt
        else now_dt + timedelta(microseconds=1)
    )
    candidate = candidate_dt.isoformat()
    if use_z and candidate.endswith("+00:00"):
        candidate = candidate[:-6] + "Z"
    while candidate in prev_set:
        candidate_dt = candidate_dt + timedelta(microseconds=1)
        candidate = candidate_dt.isoformat()
        if use_z and candidate.endswith("+00:00"):
            candidate = candidate[:-6] + "Z"
    return candidate


def _emit_ledger(username: str, action: str, entity_id: int, payload: dict | None, actor: str = "web", *, tx_id: str | None = None, event_id: str | None = None) -> None:
    import agent_ledger

    agent_ledger.emit_entity_event(
        username,
        "tag",
        action,
        entity_id,
        payload,
        actor=actor,
        tx_id=tx_id,
        event_id=event_id,
    )


def _apply_tag_ledger(ctx: tx_wal.TxContext) -> None:
    if not ctx.ledger_events:
        return
    import agent_ledger

    if len(ctx.ledger_events) == 1 and ctx.ledger_events[0].get("kind") == "entity":
        ev = ctx.ledger_events[0]
        kwargs = {"actor": ev.get("actor", "web")}
        try:
            params = inspect.signature(agent_ledger.record_entity_event).parameters
            accepts_tx = "tx_id" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            accepts_tx = True
        if accepts_tx:
            kwargs["tx_id"] = ctx.tx_id
            kwargs["event_id"] = ev.get("event_id")
        agent_ledger.emit_entity_event(
            ctx.username,
            ev["entity_type"],
            ev["action"],
            ev["entity_id"],
            ev.get("payload"),
            **kwargs,
        )
    else:
        agent_ledger.emit_batch(ctx.username, ctx.ledger_events, tx_id=ctx.tx_id)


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


def _apply_tag_create_primary(ctx: tx_wal.TxContext):
    tag = copy.deepcopy(ctx.payload["tag"])
    target_key = normalize_tag_key(tag["name"])

    def apply(raw):
        store = _normalize_store(raw)
        for existing in store["tags"]:
            if existing["id"] == tag["id"] or normalize_tag_key(existing["name"]) == target_key:
                return store
        store["tags"].append(copy.deepcopy(tag))
        store["next_id"] = max(store["next_id"], tag["id"] + 1)
        return store

    locked_json_update(_file(ctx.username), _empty_store(), apply)
    return copy.deepcopy(tag)


def _is_tag_create_applied(ctx: tx_wal.TxContext) -> bool:
    tag_id = ctx.payload["tag"]["id"]
    store = _normalize_store(read_json_file(_file(ctx.username), _empty_store()))
    return any(t["id"] == tag_id for t in store["tags"])


def _apply_tag_rename_primary(ctx: tx_wal.TxContext):
    updated_tag = copy.deepcopy(ctx.payload["tag"])
    tag_id = updated_tag["id"]
    expected_ts = (ctx.expected_version or {}).get("expected_updated_at")
    post_ts = updated_tag["updated_at"]

    def apply(raw):
        store = _normalize_store(raw)
        target = next((t for t in store["tags"] if t["id"] == tag_id), None)
        if target is None:
            return store
        if target.get("updated_at") == post_ts:
            return store
        if expected_ts is not None and target.get("updated_at") != expected_ts:
            return store
        target["name"] = updated_tag["name"]
        target["color"] = updated_tag["color"]
        target["updated_at"] = post_ts
        return store

    locked_json_update(_file(ctx.username), _empty_store(), apply)
    return copy.deepcopy(updated_tag)


def _is_tag_rename_applied(ctx: tx_wal.TxContext) -> bool:
    tag_id = ctx.payload["tag"]["id"]
    post_ts = ctx.payload["tag"]["updated_at"]
    store = _normalize_store(read_json_file(_file(ctx.username), _empty_store()))
    target = next((t for t in store["tags"] if t["id"] == tag_id), None)
    return target is not None and target.get("updated_at") == post_ts


def _clear_tag_references(username: str, tag_id: int, *, now: str | None = None) -> None:
    stamp = now or _now_iso()
    user_root = user_paths.user_dir(username)

    todos_path = user_root / "custom_todos.json"
    if todos_path.exists():
        current_todos = read_json_file(todos_path, [])
        if isinstance(current_todos, list) and any(
            isinstance(t, dict) and t.get("tag_id") == tag_id for t in current_todos
        ):
            def clear_custom(todos):
                if not isinstance(todos, list):
                    return todos
                for todo in todos:
                    if isinstance(todo, dict) and todo.get("tag_id") == tag_id:
                        todo["tag_id"] = None
                        todo["updated_at"] = stamp
                return todos

            locked_json_update(todos_path, [], clear_custom)

    recurring_path = user_root / "recurring_todos.json"
    if recurring_path.exists():
        current_rec = read_json_file(recurring_path, {"version": 1, "next_series_id": 1, "series": []})
        if isinstance(current_rec, dict) and any(
            isinstance(s, dict) and s.get("tag_id") == tag_id for s in (current_rec.get("series") or [])
        ):
            def clear_recurring(store):
                if not isinstance(store, dict):
                    return store
                for series in store.get("series") or []:
                    if isinstance(series, dict) and series.get("tag_id") == tag_id:
                        series["tag_id"] = None
                        series["updated_at"] = stamp
                return store

            locked_json_update(recurring_path, {"version": 1, "next_series_id": 1, "series": []}, clear_recurring)


def _apply_tag_delete_primary(ctx: tx_wal.TxContext):
    tag_id = ctx.payload["tag_id"]

    def apply(raw):
        store = _normalize_store(raw)
        store["tags"] = [t for t in store["tags"] if t["id"] != tag_id]
        return store

    locked_json_update(_file(ctx.username), _empty_store(), apply)
    return True


def _is_tag_delete_applied(ctx: tx_wal.TxContext) -> bool:
    tag_id = ctx.payload["tag_id"]
    store = _normalize_store(read_json_file(_file(ctx.username), _empty_store()))
    return all(t["id"] != tag_id for t in store["tags"])


def _apply_tag_delete_secondary(ctx: tx_wal.TxContext) -> None:
    _clear_tag_references(ctx.username, ctx.payload["tag_id"], now=ctx.payload.get("now"))


tx_wal.register_handler(
    "tag_create",
    tx_wal.TxHandler(
        apply_primary=_apply_tag_create_primary,
        is_primary_applied=_is_tag_create_applied,
        apply_ledger=_apply_tag_ledger,
    ),
)
tx_wal.register_handler(
    "tag_rename",
    tx_wal.TxHandler(
        apply_primary=_apply_tag_rename_primary,
        is_primary_applied=_is_tag_rename_applied,
        apply_ledger=_apply_tag_ledger,
    ),
)
tx_wal.register_handler(
    "tag_delete",
    tx_wal.TxHandler(
        apply_primary=_apply_tag_delete_primary,
        apply_secondary=_apply_tag_delete_secondary,
        is_primary_applied=_is_tag_delete_applied,
        apply_ledger=_apply_tag_ledger,
    ),
)


def create_tag(username: str, name: str, color: str | None = None, *, actor: str = "web") -> dict:
    clean_name = validate_tag_name(name)
    explicit_color = validate_tag_color(color) if color is not None else None
    target_key = normalize_tag_key(clean_name)

    def plan():
        store = _normalize_store(read_json_file(_file(username), _empty_store()))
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
        return tx_wal.TxPlan(
            payload={"tag": tag},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "tag",
                "action": "created",
                "entity_id": tag["id"],
                "payload": dict(tag),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "custom_tags.json",
                "entity_key": str(tag["id"]),
                "expected_updated_at": None,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "custom_tags.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(tag),
        )

    return tx_wal.execute_tx(username, "tag_create", plan_fn=plan)


def get_or_create_tag(username: str, name: str, color: str | None = None, *, actor: str = "web") -> dict:
    clean_name = validate_tag_name(name)
    explicit_color = validate_tag_color(color) if color is not None else None
    target_key = normalize_tag_key(clean_name)

    def plan():
        store = _normalize_store(read_json_file(_file(username), _empty_store()))
        for existing in store["tags"]:
            if normalize_tag_key(existing["name"]) == target_key:
                return tx_wal.TxPlan(payload={}, result=copy.deepcopy(existing), skip=True)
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
        return tx_wal.TxPlan(
            payload={"tag": tag},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "tag",
                "action": "created",
                "entity_id": tag["id"],
                "payload": dict(tag),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "custom_tags.json",
                "entity_key": str(tag["id"]),
                "expected_updated_at": None,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "custom_tags.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(tag),
        )

    return tx_wal.execute_tx(username, "tag_create", plan_fn=plan)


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

    def plan():
        store = _normalize_store(read_json_file(_file(username), _empty_store()))
        target = next((tag for tag in store["tags"] if tag["id"] == tag_id), None)
        if target is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        if target_key is not None:
            for other in store["tags"]:
                if other["id"] != tag_id and normalize_tag_key(other["name"]) == target_key:
                    raise ActionConflictError("标签名称已存在")
        expected_ts = target.get("updated_at")
        now = _next_monotonic_iso(expected_ts, _now_iso())
        updated_tag = dict(target)
        if clean_name is not None:
            updated_tag["name"] = clean_name
        if clean_color is not None:
            updated_tag["color"] = clean_color
        updated_tag["updated_at"] = now
        return tx_wal.TxPlan(
            payload={"tag": updated_tag},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "tag",
                "action": "updated",
                "entity_id": tag_id,
                "payload": dict(updated_tag),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "custom_tags.json",
                "entity_key": str(tag_id),
                "expected_updated_at": expected_ts,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "custom_tags.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(updated_tag),
        )

    return tx_wal.execute_tx(username, "tag_rename", plan_fn=plan)


def delete_tag(username: str, tag_id: int, *, actor: str = "web") -> bool:
    if isinstance(tag_id, bool) or not isinstance(tag_id, int) or tag_id < 1:
        return False

    def plan():
        store = _normalize_store(read_json_file(_file(username), _empty_store()))
        target = next((tag for tag in store["tags"] if tag["id"] == tag_id), None)
        if target is None:
            return tx_wal.TxPlan(payload={}, result=False, skip=True)
        user_root = user_paths.user_dir(username)
        todos_path = user_root / "custom_todos.json"
        if todos_path.exists():
            read_json_file(todos_path, [])
        recurring_path = user_root / "recurring_todos.json"
        if recurring_path.exists():
            read_json_file(recurring_path, {"version": 1, "next_series_id": 1, "series": []})
        now = _now_iso()
        return tx_wal.TxPlan(
            payload={"tag_id": tag_id, "tag_name": target["name"], "now": now},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "tag",
                "action": "deleted",
                "entity_id": tag_id,
                "payload": {"id": tag_id, "name": target["name"]},
                "actor": actor,
            }],
            expected_version={
                "entity_file": "custom_tags.json",
                "entity_key": str(tag_id),
                "expected_updated_at": target.get("updated_at"),
                "post_updated_at": now,
            },
            recovery_info={
                "primary_file": "custom_tags.json",
                "secondary_files": ["custom_todos.json", "recurring_todos.json"],
                "ledger_required": True,
            },
            result=True,
        )

    return bool(tx_wal.execute_tx(username, "tag_delete", plan_fn=plan))
