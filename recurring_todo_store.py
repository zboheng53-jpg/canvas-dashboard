"""Recurring todo storage and occurrence expansion.

Each recurring series generates one pending item at a time for the homepage,
strictly selecting the earliest pending (uncompleted, unskipped) occurrence.
Overdue occurrences block subsequent ones until completed or skipped.
"""
import copy
from datetime import date, datetime, timedelta, timezone
import inspect
import tx_wal
import user_paths
from storage import locked_json_update, read_json_file
from task_state import personal_task_fields
from time_semantics import (
    SHANGHAI_TZ,
    now_shanghai,
    now_utc_iso,
    today_shanghai,
    today_shanghai_iso,
)
from action_contract import (
    ActionConflictError,
    ActionValidationError,
    action_fields,
    apply_tracking_fields,
    check_version,
    fingerprint,
    recurring_action_ref,
    replay,
    short_title,
)

CST = SHANGHAI_TZ


_UNSET = object()


def _emit_ledger(username, action, entity_id, payload, actor="web", *, tx_id=None, event_id=None):
    import agent_ledger
    agent_ledger.emit_entity_event(
        username, "recurring_todo", action, entity_id, payload, actor=actor, tx_id=tx_id, event_id=event_id
    )


def _apply_recurring_ledger(ctx: tx_wal.TxContext):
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


def _apply_recurring_primary(ctx: tx_wal.TxContext):
    sub_op = ctx.payload["sub_op"]
    if sub_op == "create_series":
        entry = copy.deepcopy(ctx.payload["entry"])

        def apply_create(store):
            store.setdefault("series", [])
            if any(s.get("id") == entry["id"] for s in store["series"]):
                return store
            req_id = entry.get("request_id")
            if req_id and any(s.get("request_id") == req_id for s in store["series"]):
                return store
            store["series"].append(copy.deepcopy(entry))
            store["next_series_id"] = max(store.get("next_series_id", 1), entry["id"] + 1)
            return store

        locked_json_update(_store_file(ctx.username), _empty_store(), apply_create)
        return copy.deepcopy(entry)

    if sub_op in ("update_series", "stop_series", "delete_series", "mutate_occurrence"):
        post_series = copy.deepcopy(ctx.payload["post_series"])
        series_id = post_series["id"]
        expected_ts = (ctx.expected_version or {}).get("expected_updated_at")
        post_ts = post_series["updated_at"]

        def apply_replace(store):
            series_list = store.setdefault("series", [])
            for idx, s in enumerate(series_list):
                if s.get("id") == series_id:
                    if s.get("updated_at") == post_ts:
                        return store
                    if expected_ts is not None and s.get("updated_at") != expected_ts:
                        return store
                    series_list[idx] = copy.deepcopy(post_series)
                    break
            return store

        locked_json_update(_store_file(ctx.username), _empty_store(), apply_replace)
        return ctx.result

    raise ValueError(f"Unsupported recurring sub_op: {sub_op}")


def _is_recurring_primary_applied(ctx: tx_wal.TxContext) -> bool:
    store = read_json_file(_store_file(ctx.username), _empty_store())
    series_list = store.get("series", [])
    sub_op = ctx.payload["sub_op"]
    if sub_op == "create_series":
        return any(s.get("id") == ctx.payload["entry"]["id"] for s in series_list)
    post_series = ctx.payload["post_series"]
    return any(
        s.get("id") == post_series["id"] and s.get("updated_at") == post_series["updated_at"]
        for s in series_list
    )


tx_wal.register_handler(
    "recurring_mutation",
    tx_wal.TxHandler(
        apply_primary=_apply_recurring_primary,
        is_primary_applied=_is_recurring_primary_applied,
        apply_ledger=_apply_recurring_ledger,
    ),
)


def _validate_tag_id(username, tag_id):
    if tag_id is None:
        return None
    import tag_store
    if tag_store.get_tag(username, tag_id) is None:
        raise ActionValidationError("标签不存在")
    return tag_id


def _store_file(username):
    return user_paths.user_dir(username) / "recurring_todos.json"


def _empty_store():
    return {"version": 1, "next_series_id": 1, "series": []}


def _now_iso():
    return now_utc_iso()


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
        now_dt = now_dt.replace(tzinfo=timezone.utc)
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


def load_store(username):
    return read_json_file(_store_file(username), _empty_store())


def get_series(username, series_id):
    store = load_store(username)
    for s in store.get("series", []):
        if s.get("id") == int(series_id) and not s.get("deleted_at"):
            return s
    return None


def _validate_series_payload(payload):
    title = short_title(payload.get("title") or payload.get("text"))
    first_due = payload.get("first_due_date") or payload.get("due_date")
    if not first_due:
        raise ActionValidationError("首次截止日期不能为空，格式为 YYYY-MM-DD")
    try:
        first_due_date = date.fromisoformat(first_due)
    except (TypeError, ValueError):
        raise ActionValidationError("首次截止日期格式不正确，请使用 YYYY-MM-DD")

    interval_weeks = payload.get("interval_weeks")
    if interval_weeks is None:
        interval_weeks = 1
    if interval_weeks not in (1, 2):
        raise ActionValidationError("重复间隔必须为 1（每周）或 2（隔周）")

    end_date = payload.get("end_date")
    if end_date:
        try:
            end_d = date.fromisoformat(end_date)
        except (TypeError, ValueError):
            raise ActionValidationError("结束日期格式不正确，请使用 YYYY-MM-DD") from None
        if end_d < first_due_date:
            raise ActionValidationError("结束日期不能早于首次截止日期")
        end_date = end_d.isoformat()
    else:
        end_date = None

    details = (payload.get("details") or "").strip()
    if len(details) > 12000:
        raise ActionValidationError("详情最多 12000 字")

    fields = action_fields(payload)
    result = {
        "title": title,
        "details": details,
        "first_due_date": first_due_date.isoformat(),
        "interval_weeks": int(interval_weeks),
        "end_date": end_date,
    }
    if "tag_id" in fields:
        result["tag_id"] = fields["tag_id"]
    return result


def create_series(username, payload, *, actor="web"):
    clean = _validate_series_payload(payload)
    if "tag_id" in clean:
        _validate_tag_id(username, clean["tag_id"])

    def plan():
        store = read_json_file(_store_file(username), _empty_store())
        series_list = store.get("series", [])
        existing = replay(series_list, payload)
        if existing:
            return tx_wal.TxPlan(payload={}, result=copy.deepcopy(existing), skip=True)

        series_id = max(store.get("next_series_id", 1), max((s.get("id", 0) for s in series_list), default=0) + 1)
        now = _now_iso()
        entry = {
            "id": series_id,
            "title": clean["title"],
            "details": clean["details"],
            "first_due_date": clean["first_due_date"],
            "interval_weeks": clean["interval_weeks"],
            "end_date": clean["end_date"],
            "tag_id": clean.get("tag_id"),
            "stopped_at": None,
            "created_at": now,
            "updated_at": now,
            "request_id": payload.get("request_id"),
            "request_fingerprint": fingerprint(payload),
            "rule_segments": [
                {
                    "effective_from": clean["first_due_date"],
                    "interval_weeks": clean["interval_weeks"],
                    "end_date": clean["end_date"],
                }
            ],
            "occurrences": {},
        }
        return tx_wal.TxPlan(
            payload={"sub_op": "create_series", "entry": entry},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "recurring_todo",
                "action": "created",
                "entity_id": entry["id"],
                "payload": {
                    **copy.deepcopy(entry),
                    "new_pending_ref": recurring_action_ref(series_id, entry["first_due_date"]),
                },
                "actor": actor,
            }],
            expected_version={
                "entity_file": "recurring_todos.json",
                "entity_key": str(series_id),
                "expected_updated_at": None,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "recurring_todos.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(entry),
        )

    return tx_wal.execute_tx(username, "recurring_mutation", plan_fn=plan)


def update_series_rule(username, series_id, changes, expected_updated_at=None, *, actor="web"):
    series_id = int(series_id)
    validated = action_fields(changes)
    if "tag_id" in validated:
        _validate_tag_id(username, validated["tag_id"])

    def plan():
        store = read_json_file(_store_file(username), _empty_store())
        target = next(
            (s for s in store.get("series", []) if s.get("id") == series_id and not s.get("deleted_at")),
            None,
        )
        if target is None:
            raise ActionValidationError("未找到指定重复待办系列")
        if expected_updated_at:
            check_version(target, {"expected_updated_at": expected_updated_at})

        expected_ts = target.get("updated_at")
        s = copy.deepcopy(target)
        if "title" in changes:
            s["title"] = short_title(changes["title"])
        if "details" in changes:
            det = (changes["details"] or "").strip()
            if len(det) > 12000:
                raise ActionValidationError("详情最多 12000 字")
            s["details"] = det
        if "tag_id" in validated:
            s["tag_id"] = validated["tag_id"]

        if "interval_weeks" in changes or "end_date" in changes:
            new_interval = changes.get("interval_weeks", s.get("interval_weeks", 1))
            if new_interval not in (1, 2):
                raise ActionValidationError("重复间隔必须为 1 或 2")
            new_end = changes.get("end_date", s.get("end_date"))
            if new_end:
                new_end = date.fromisoformat(new_end).isoformat()

            effective_from = changes.get("effective_from")
            if effective_from:
                effective_from = date.fromisoformat(effective_from).isoformat()
            else:
                today_d = today_shanghai()
                today_str = today_d.isoformat()
                all_occs = expand_occurrences(
                    s,
                    today_d,
                    today_d + timedelta(days=60),
                    today_iso=today_str,
                )
                future_occs = [o for o in all_occs if o["due_date"] >= today_str and o["status"] == "pending"]
                effective_from = future_occs[0]["original_due_date"] if future_occs else today_str

            s.setdefault("rule_segments", [])
            s["rule_segments"].append({
                "effective_from": effective_from,
                "interval_weeks": int(new_interval),
                "end_date": new_end,
            })
            s["interval_weeks"] = int(new_interval)
            s["end_date"] = new_end

        s["updated_at"] = _next_monotonic_iso(expected_ts, _now_iso())
        return tx_wal.TxPlan(
            payload={"sub_op": "update_series", "post_series": s},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "recurring_todo",
                "action": "updated",
                "entity_id": series_id,
                "payload": copy.deepcopy(s),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "recurring_todos.json",
                "entity_key": str(series_id),
                "expected_updated_at": expected_ts,
                "post_updated_at": s["updated_at"],
            },
            recovery_info={"primary_file": "recurring_todos.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(s),
        )

    return tx_wal.execute_tx(username, "recurring_mutation", plan_fn=plan)


def stop_series(username, series_id, stop_date=None, *, actor="web"):
    series_id = int(series_id)
    if not stop_date:
        stop_date = today_shanghai_iso()

    def plan():
        store = read_json_file(_store_file(username), _empty_store())
        target = next(
            (s for s in store.get("series", []) if s.get("id") == series_id and not s.get("deleted_at")),
            None,
        )
        if target is None:
            raise ActionValidationError("未找到指定重复待办系列")
        expected_ts = target.get("updated_at")
        s = copy.deepcopy(target)
        s["stopped_at"] = stop_date
        s["updated_at"] = _next_monotonic_iso(expected_ts, _now_iso())
        return tx_wal.TxPlan(
            payload={"sub_op": "stop_series", "post_series": s},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "recurring_todo",
                "action": "stopped",
                "entity_id": series_id,
                "payload": copy.deepcopy(s),
                "actor": actor,
            }],
            expected_version={
                "entity_file": "recurring_todos.json",
                "entity_key": str(series_id),
                "expected_updated_at": expected_ts,
                "post_updated_at": s["updated_at"],
            },
            recovery_info={"primary_file": "recurring_todos.json", "secondary_files": [], "ledger_required": True},
            result=copy.deepcopy(s),
        )

    return tx_wal.execute_tx(username, "recurring_mutation", plan_fn=plan)


def delete_series(username, series_id, *, actor="web"):
    series_id = int(series_id)

    def plan():
        store = read_json_file(_store_file(username), _empty_store())
        target = next(
            (s for s in store.get("series", []) if s.get("id") == series_id and not s.get("deleted_at")),
            None,
        )
        if target is None:
            return tx_wal.TxPlan(payload={}, result=False, skip=True)
        expected_ts = target.get("updated_at")
        s = copy.deepcopy(target)
        now = _next_monotonic_iso(expected_ts, _now_iso())
        s["deleted_at"] = now
        s["updated_at"] = now
        return tx_wal.TxPlan(
            payload={"sub_op": "delete_series", "post_series": s},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "recurring_todo",
                "action": "deleted",
                "entity_id": series_id,
                "payload": {"id": series_id},
                "actor": actor,
            }],
            expected_version={
                "entity_file": "recurring_todos.json",
                "entity_key": str(series_id),
                "expected_updated_at": expected_ts,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "recurring_todos.json", "secondary_files": [], "ledger_required": True},
            result=True,
        )

    return bool(tx_wal.execute_tx(username, "recurring_mutation", plan_fn=plan))


def mutate_occurrence(
    username,
    series_id,
    orig_due_date,
    *,
    done=_UNSET,
    skipped=_UNSET,
    changes=None,
    actor="web",
):
    """Coalesce completion, skip, and field/tracking updates for an occurrence into 1 WAL tx."""
    series_id = int(series_id)
    orig_due_date = date.fromisoformat(orig_due_date).isoformat()
    changes = dict(changes) if changes else {}
    validated = action_fields(changes) if changes else {}
    if "tag_id" in validated:
        _validate_tag_id(username, validated["tag_id"])

    def plan():
        store = read_json_file(_store_file(username), _empty_store())
        target = next(
            (s for s in store.get("series", []) if s.get("id") == series_id and not s.get("deleted_at")),
            None,
        )
        if target is None:
            raise ActionValidationError("未找到指定的重复待办或该期次不可操作")

        expected_ts = target.get("updated_at")
        s = copy.deepcopy(target)
        occs = s.setdefault("occurrences", {})
        occ = occs.setdefault(orig_due_date, {})
        previous_due = occ.get("due_date") or orig_due_date
        previous_status = occ.get("status", "pending")
        if occ.get("status") == "deleted":
            raise ActionValidationError("已完成且已过截止的本次事项已永久删除")

        now = _next_monotonic_iso(expected_ts, _now_iso())
        ledger_actions: list[str] = []

        if done is not _UNSET:
            if done:
                occ["status"] = "completed"
                occ["completed_at"] = now
                occ["skipped_at"] = None
            else:
                occ["status"] = "pending"
                occ["completed_at"] = None
                occ["skipped_at"] = None
            occ.pop("completed_archived", None)
            ledger_actions.append("completed" if done else "reopened")

        if skipped is not _UNSET:
            if skipped:
                occ["status"] = "skipped"
                occ["skipped_at"] = now
                occ["completed_at"] = None
            else:
                if done is _UNSET:
                    occ["status"] = "pending"
                    occ["completed_at"] = None
                occ["skipped_at"] = None
            ledger_actions.append("skipped" if skipped else "unskipped")

        if changes:
            if "title" in changes:
                occ["title"] = short_title(changes["title"]) if changes["title"] else None
            if "details" in changes:
                occ["details"] = (changes["details"] or "").strip() if changes["details"] is not None else None
            if "due_date" in changes:
                due_val = changes["due_date"]
                occ["due_date"] = date.fromisoformat(due_val).isoformat() if due_val else None
            if "tag_id" in validated:
                s["tag_id"] = validated["tag_id"]
            if any(k in validated for k in ("tracking_state", "snooze_until", "review")):
                apply_tracking_fields(occ, validated, now)
            ledger_actions.append("updated")

        occ["updated_at"] = now
        s["updated_at"] = now
        entity_id = f"{series_id}:{orig_due_date}"
        event_payload = copy.deepcopy(occ)
        if (occ.get("due_date") or orig_due_date) != previous_due:
            event_payload["deadline_changed"] = True
        if event_payload.get("deadline_changed") or occ.get("status", "pending") != previous_status:
            # Moving or resolving one occurrence can expose a different one on the homepage.
            today = today_shanghai()
            current = get_homepage_item_for_series(s, today)
            if current:
                prior = get_homepage_item_for_series(target, today)
                if not prior or current["canonical_ref"] != prior["canonical_ref"]:
                    event_payload["new_pending_ref"] = current["canonical_ref"]
        events = [
            {
                "kind": "entity",
                "entity_type": "recurring_todo",
                "action": act,
                "entity_id": entity_id,
                "payload": event_payload,
                "actor": actor,
            }
            for act in ledger_actions
        ]
        result = {"series": copy.deepcopy(s), "occurrence": copy.deepcopy(occ)}
        return tx_wal.TxPlan(
            payload={"sub_op": "mutate_occurrence", "post_series": s},
            ledger_events=events,
            expected_version={
                "entity_file": "recurring_todos.json",
                "entity_key": f"{series_id}:{orig_due_date}",
                "expected_updated_at": expected_ts,
                "post_updated_at": now,
            },
            recovery_info={"primary_file": "recurring_todos.json", "secondary_files": [], "ledger_required": True},
            result=result,
        )

    return tx_wal.execute_tx(username, "recurring_mutation", plan_fn=plan)


def complete_occurrence(username, series_id, orig_due_date, done, *, actor="web"):
    return mutate_occurrence(username, series_id, orig_due_date, done=bool(done), actor=actor)


def skip_occurrence(username, series_id, orig_due_date, skip=True, *, actor="web"):
    return mutate_occurrence(username, series_id, orig_due_date, skipped=bool(skip), actor=actor)


def update_occurrence(username, series_id, orig_due_date, changes, *, actor="web"):
    return mutate_occurrence(username, series_id, orig_due_date, changes=changes, actor=actor)


def expand_occurrences(series, start_bound, end_bound, max_count=None, *, today_iso=None):
    """Expand scheduled occurrences between start_bound and end_bound.

    Uses O(#segments) mathematical stepping to jump directly to the first
    occurrence >= start_bound without silent truncation at 100 items.
    """
    if series.get("deleted_at"):
        return []

    first_due = date.fromisoformat(series["first_due_date"])
    interval_weeks = int(series.get("interval_weeks", 1))
    series_end = date.fromisoformat(series["end_date"]) if series.get("end_date") else None
    stopped_at = date.fromisoformat(series["stopped_at"]) if series.get("stopped_at") else None
    raw_segments = series.get("rule_segments") or []

    parsed_segments = []
    for seg in raw_segments:
        try:
            seg_start = date.fromisoformat(seg["effective_from"])
        except (KeyError, TypeError, ValueError):
            continue
        parsed_segments.append((seg_start, seg))

    def get_rule_for_date(d):
        for seg_start, seg in reversed(parsed_segments):
            if d >= seg_start:
                return seg
        return {"interval_weeks": interval_weeks, "end_date": series.get("end_date")}

    seg_starts = sorted({seg_start for seg_start, _ in parsed_segments})

    series_limit = min((bound for bound in (series_end, stopped_at) if bound is not None), default=date.max)
    upper_bound = min(end_bound, series_limit)

    resolved_today_iso = today_iso or today_shanghai_iso()
    occ_map = series.get("occurrences") or {}

    def build_item(orig_iso):
        item = _occurrence_view(series, orig_iso, today_iso=resolved_today_iso)
        return {**item, "source": "custom"} if item is not None else None

    occurrences = []
    seen_orig = set()

    # Mathematical jump from first_due to the first scheduled occurrence >= start_bound
    current_due = first_due
    if start_bound is not None and current_due < start_bound:
        while current_due < start_bound:
            rule = get_rule_for_date(current_due)
            step_days = max(1, int(rule.get("interval_weeks", 1))) * 7
            next_seg = next((s for s in seg_starts if s > current_due), None)
            jump_target = min(start_bound, next_seg) if next_seg is not None else start_bound
            diff_days = (jump_target - current_due).days
            steps = (diff_days + step_days - 1) // step_days
            current_due = current_due + timedelta(days=steps * step_days)

    # Exceptions can move an occurrence into the window from either direction.
    if start_bound is not None and occ_map:
        for orig_iso in sorted(occ_map):
            try:
                orig_date = date.fromisoformat(orig_iso)
            except ValueError:
                continue
            if orig_date < first_due or orig_date > series_limit or current_due <= orig_date <= upper_bound:
                continue
            override_due = occ_map[orig_iso].get("due_date")
            if not override_due:
                continue
            try:
                override_date = date.fromisoformat(override_due)
            except ValueError:
                continue
            if start_bound <= override_date <= end_bound:
                item = build_item(orig_iso)
                if item is not None:
                    occurrences.append(item)
                    seen_orig.add(orig_iso)
                    if max_count is not None and len(occurrences) >= max_count:
                        return occurrences

    while current_due <= upper_bound:
        if max_count is not None and len(occurrences) >= max_count:
            break

        current_iso = current_due.isoformat()
        if current_iso not in seen_orig:
            item = build_item(current_iso)
            if item is not None:
                occurrences.append(item)
                seen_orig.add(current_iso)

        rule = get_rule_for_date(current_due)
        step_days = max(1, int(rule.get("interval_weeks", 1))) * 7
        current_due = current_due + timedelta(days=step_days)

    return occurrences


def get_homepage_item_for_series(series, today):
    """Select at most ONE occurrence for the homepage: earliest pending within window or overdue."""
    if series.get("deleted_at"):
        return None

    # 从首次截止开始展开到未来 60 天
    first_due = date.fromisoformat(series["first_due_date"])
    search_end = max(today + timedelta(days=60), first_due + timedelta(days=60))
    occs = expand_occurrences(series, first_due, search_end, today_iso=today.isoformat())

    # 过滤出所有尚未完成、未跳过的有效期次
    pending_occs = [o for o in occs if o["status"] == "pending"]
    if not pending_occs:
        return None

    # 按实际有效截止排序，取最早的一次
    pending_occs.sort(key=lambda o: (o["due_date"], o["original_due_date"]))
    earliest = pending_occs[0]

    earliest_due = date.fromisoformat(earliest["due_date"])
    # 首页准入条件：已逾期 或 距离今天不超过 7 天
    days_left = (earliest_due - today).days
    if earliest_due < today or days_left <= 7:
        return earliest

    return None


def plan_archive_completed_occurrences(username: str) -> list[dict]:
    """Return deterministic list of completed unarchived occurrences for WAL clear_completed_todos."""
    path = _store_file(username)
    if not path.exists():
        return []
    store = read_json_file(path, _empty_store())
    targets: list[dict] = []
    for s in store.get("series", []):
        if s.get("deleted_at"):
            continue
        sid = s.get("id")
        for orig_date, meta in (s.get("occurrences") or {}).items():
            if isinstance(meta, dict) and meta.get("status") == "completed" and not meta.get("completed_archived"):
                targets.append({"series_id": sid, "orig_due_date": orig_date})
    return targets


def apply_archive_completed_occurrences(username: str, targets: list[dict]) -> int:
    """Idempotently archive exact recurring occurrences recorded in a WAL payload."""
    if not targets:
        return 0
    path = _store_file(username)
    if not path.exists():
        return 0
    by_series: dict[int, set[str]] = {}
    for entry in targets:
        by_series.setdefault(int(entry["series_id"]), set()).add(str(entry["orig_due_date"]))
    archived_count = {"value": 0}

    def update(store):
        for s in store.get("series", []):
            dates = by_series.get(s.get("id"))
            if not dates or s.get("deleted_at"):
                continue
            occs = s.get("occurrences") or {}
            for orig_date in dates:
                meta = occs.get(orig_date)
                if isinstance(meta, dict) and meta.get("status") == "completed" and not meta.get("completed_archived"):
                    meta["completed_archived"] = True
                    archived_count["value"] += 1
        return store

    locked_json_update(path, _empty_store(), update)
    return archived_count["value"]


def archive_completed_occurrences(username: str) -> int:
    """Archive completed recurring occurrences from homepage display without deleting status."""
    path = _store_file(username)
    if not path.exists():
        return 0
    archived_count = {"value": 0}

    def update(store):
        for s in store.get("series", []):
            if s.get("deleted_at"):
                continue
            for meta in (s.get("occurrences") or {}).values():
                if isinstance(meta, dict) and meta.get("status") == "completed" and not meta.get("completed_archived"):
                    meta["completed_archived"] = True
                    archived_count["value"] += 1
        return store

    locked_json_update(path, _empty_store(), update)
    return archived_count["value"]


def get_homepage_items(
    username,
    today=None,
    *,
    include_completed=False,
    completed_retention_days: int | None = None,
    exclude_archived: bool = False,
    store: dict | None = None,
):
    """Read at most one pending occurrence per series and optional completed history."""
    from platform_state import is_completed_expired

    target_today = today or today_shanghai()
    today_iso = target_today.isoformat()
    now_ref = (
        datetime.combine(today, datetime.max.time().replace(microsecond=0), tzinfo=SHANGHAI_TZ)
        if today is not None
        else now_shanghai()
    )
    if store is None:
        store = load_store(username)
    items = []
    for s in store.get("series", []):
        item = get_homepage_item_for_series(s, target_today)
        if item:
            items.append(item)
        if include_completed and not s.get("deleted_at"):
            for original, meta in s.get("occurrences", {}).items():
                if meta.get("status") == "completed":
                    if exclude_archived and meta.get("completed_archived"):
                        continue
                    if completed_retention_days is not None and completed_retention_days > 0:
                        ts = (
                            meta.get("completed_at")
                            or meta.get("updated_at")
                            or meta.get("due_date")
                            or original
                        )
                        if is_completed_expired(ts, completed_retention_days, now_ref):
                            continue
                    items.append(_occurrence_view(s, original, today_iso=today_iso))
    return items


def get_range_occurrences(username, start_date, end_date, *, today_iso=None):
    """Retrieve all occurrences for agenda / calendar within the range."""
    store = load_store(username)
    resolved_today_iso = today_iso or today_shanghai_iso()
    items = []
    for s in store.get("series", []):
        if s.get("deleted_at"):
            continue
        occs = expand_occurrences(s, start_date, end_date, today_iso=resolved_today_iso)
        for o in occs:
            d = date.fromisoformat(o["due_date"])
            if start_date <= d <= end_date:
                items.append(o)
    return items


def get_occurrence_by_ref(username, ref, *, today_iso=None):
    """Retrieve a single occurrence by action ref (recurring:<series_id>:<orig_due_date>)."""
    if not ref or not ref.startswith("recurring:"):
        return None
    parts = ref.split(":", 2)
    if len(parts) != 3:
        return None
    _, series_id_str, orig_due_date = parts
    try:
        series_id = int(series_id_str)
        date.fromisoformat(orig_due_date)
    except (ValueError, TypeError):
        return None

    series = get_series(username, series_id)
    if not series or series.get("deleted_at"):
        return None

    return _occurrence_view(series, orig_due_date, today_iso=today_iso)


def _occurrence_view(series, orig_due_date, *, today_iso=None):
    ref = recurring_action_ref(series["id"], orig_due_date)
    occ_meta = (series.get("occurrences") or {}).get(orig_due_date, {})
    status = occ_meta.get("status", "pending")
    if status == "deleted":
        return None
    effective_due = occ_meta.get("due_date") or orig_due_date
    effective_title = occ_meta.get("title") or series["title"]
    effective_details = occ_meta.get("details") if occ_meta.get("details") is not None else series.get("details", "")

    last_reviewed_at = occ_meta.get("last_reviewed_at")
    fields = personal_task_fields({**occ_meta, "due_date": effective_due}, today_iso=today_iso)

    return {
        **fields,
        "id": f"recurring_{series['id']}_{orig_due_date}",
        "series_id": series["id"],
        "original_due_date": orig_due_date,
        "due_date": effective_due,
        "due_str": effective_due,
        "due_ts": f"{effective_due}T23:59:59",
        "title": effective_title,
        "details": effective_details,
        "interval_weeks": series.get("interval_weeks", 1),
        "repeat_label": "每周" if series.get("interval_weeks") == 1 else "隔周",
        "is_recurring": True,
        "source": "recurring",
        "source_type": "recurring",
        "category": "重复待办",
        "ref": ref,
        "action_ref": ref,
        "canonical_ref": ref,
        "skipped": status == "skipped",
        "status": status,
        "commitment": "obligation",
        "active": not bool(series.get("deleted_at")),
        "editable": True,
        "deletable": True,
        "can_complete": True,
        "tag_id": series.get("tag_id"),
        "last_reviewed_at": last_reviewed_at,
        "completed_at": occ_meta.get("completed_at"),
        "skipped_at": occ_meta.get("skipped_at"),
        "updated_at": occ_meta.get("updated_at") or series.get("updated_at"),
        "created_at": series.get("created_at"),
        "series_created_at": series.get("created_at"),
    }

