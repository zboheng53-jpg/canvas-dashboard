"""Recurring todo storage and occurrence expansion.

Each recurring series generates one pending item at a time for the homepage,
strictly selecting the earliest pending (uncompleted, unskipped) occurrence.
Overdue occurrences block subsequent ones until completed or skipped.
"""
from datetime import date, datetime, timedelta
import user_paths
from storage import locked_json_update, read_json_file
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
    is_deferred,
    replay,
    short_title,
)

CST = SHANGHAI_TZ


def _emit_ledger(username, action, entity_id, payload, actor="web"):
    try:
        import agent_ledger
        emit = getattr(agent_ledger, "record_entity_event", None)
        if emit:
            emit(username, "recurring_todo", action, entity_id, payload, actor=actor)
    except Exception:
        pass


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
    created = {}
    replayed = {"value": False}

    def update(store):
        store.setdefault("series", [])
        existing = replay(store["series"], payload)
        if existing:
            created.update(existing)
            replayed["value"] = True
            return store

        series_id = max(store.get("next_series_id", 1), max((s.get("id", 0) for s in store["series"]), default=0) + 1)
        store["next_series_id"] = series_id + 1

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
        store["series"].append(entry)
        created.update(entry)
        return store

    locked_json_update(_store_file(username), _empty_store(), update)
    if not replayed["value"]:
        _emit_ledger(username, "created", created["id"], created, actor=actor)
    return created


def update_series_rule(username, series_id, changes, expected_updated_at=None, *, actor="web"):
    series_id = int(series_id)
    validated = action_fields(changes)
    if "tag_id" in validated:
        _validate_tag_id(username, validated["tag_id"])
    updated = {}

    def update(store):
        for s in store.get("series", []):
            if s.get("id") != series_id or s.get("deleted_at"):
                continue
            if expected_updated_at:
                check_version(s, {"expected_updated_at": expected_updated_at})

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
                    # 默认使用最近一次尚未到期的日期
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

            s["updated_at"] = _now_iso()
            updated.update(s)
            break
        return store

    locked_json_update(_store_file(username), _empty_store(), update)
    if not updated:
        raise ActionValidationError("未找到指定重复待办系列")
    _emit_ledger(username, "updated", series_id, updated, actor=actor)
    return updated


def stop_series(username, series_id, stop_date=None, *, actor="web"):
    series_id = int(series_id)
    if not stop_date:
        stop_date = today_shanghai_iso()
    updated = {}

    def update(store):
        for s in store.get("series", []):
            if s.get("id") == series_id and not s.get("deleted_at"):
                s["stopped_at"] = stop_date
                s["updated_at"] = _now_iso()
                updated.update(s)
                break
        return store

    locked_json_update(_store_file(username), _empty_store(), update)
    if not updated:
        raise ActionValidationError("未找到指定重复待办系列")
    _emit_ledger(username, "stopped", series_id, updated, actor=actor)
    return updated


def delete_series(username, series_id, *, actor="web"):
    series_id = int(series_id)
    found = {"value": False}

    def update(store):
        for s in store.get("series", []):
            if s.get("id") == series_id and not s.get("deleted_at"):
                s["deleted_at"] = _now_iso()
                s["updated_at"] = s["deleted_at"]
                found["value"] = True
                break
        return store

    locked_json_update(_store_file(username), _empty_store(), update)
    if found["value"]:
        _emit_ledger(username, "deleted", series_id, {"id": series_id}, actor=actor)
    return found["value"]


def complete_occurrence(username, series_id, orig_due_date, done, *, actor="web"):
    series_id = int(series_id)
    orig_due_date = date.fromisoformat(orig_due_date).isoformat()
    updated = {}

    def update(store):
        for s in store.get("series", []):
            if s.get("id") != series_id or s.get("deleted_at"):
                continue
            occs = s.setdefault("occurrences", {})
            occ = occs.setdefault(orig_due_date, {})
            if occ.get("status") == "deleted":
                raise ActionValidationError("已完成且已过截止的本次事项已永久删除")
            if done:
                occ["status"] = "completed"
                occ["completed_at"] = _now_iso()
                occ["skipped_at"] = None
            else:
                occ["status"] = "pending"
                occ["completed_at"] = None
                occ["skipped_at"] = None
            occ.pop("completed_archived", None)
            occ["updated_at"] = _now_iso()
            s["updated_at"] = occ["updated_at"]
            updated.update({"series": s, "occurrence": occ})
            break
        return store

    locked_json_update(_store_file(username), _empty_store(), update)
    if not updated:
        raise ActionValidationError("未找到指定的重复待办或该期次不可操作")
    _emit_ledger(
        username,
        "completed" if done else "reopened",
        f"{series_id}:{orig_due_date}",
        updated["occurrence"],
        actor=actor,
    )
    return updated


def skip_occurrence(username, series_id, orig_due_date, skip=True, *, actor="web"):
    series_id = int(series_id)
    orig_due_date = date.fromisoformat(orig_due_date).isoformat()
    updated = {}

    def update(store):
        for s in store.get("series", []):
            if s.get("id") != series_id or s.get("deleted_at"):
                continue
            occs = s.setdefault("occurrences", {})
            occ = occs.setdefault(orig_due_date, {})
            if occ.get("status") == "deleted":
                raise ActionValidationError("已完成且已过截止的本次事项已永久删除")
            if skip:
                occ["status"] = "skipped"
                occ["skipped_at"] = _now_iso()
                occ["completed_at"] = None
            else:
                occ["status"] = "pending"
                occ["skipped_at"] = None
                occ["completed_at"] = None
            occ["updated_at"] = _now_iso()
            s["updated_at"] = occ["updated_at"]
            updated.update({"series": s, "occurrence": occ})
            break
        return store

    locked_json_update(_store_file(username), _empty_store(), update)
    if not updated:
        raise ActionValidationError("未找到指定的重复待办或该期次不可操作")
    _emit_ledger(
        username,
        "skipped" if skip else "unskipped",
        f"{series_id}:{orig_due_date}",
        updated["occurrence"],
        actor=actor,
    )
    return updated


def update_occurrence(username, series_id, orig_due_date, changes, *, actor="web"):
    series_id = int(series_id)
    orig_due_date = date.fromisoformat(orig_due_date).isoformat()
    validated = action_fields(changes)
    if "tag_id" in validated:
        _validate_tag_id(username, validated["tag_id"])
    updated = {}

    def update(store):
        for s in store.get("series", []):
            if s.get("id") != series_id or s.get("deleted_at"):
                continue
            occs = s.setdefault("occurrences", {})
            occ = occs.setdefault(orig_due_date, {})
            if occ.get("status") == "deleted":
                raise ActionValidationError("已完成且已过截止的本次事项已永久删除")

            now = _now_iso()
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

            occ["updated_at"] = now
            s["updated_at"] = now
            updated.update({"series": s, "occurrence": occ})
            break
        return store

    locked_json_update(_store_file(username), _empty_store(), update)
    if not updated:
        raise ActionValidationError("未找到指定的重复待办或该期次不可操作")
    _emit_ledger(
        username,
        "updated",
        f"{series_id}:{orig_due_date}",
        updated["occurrence"],
        actor=actor,
    )
    return updated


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

    upper_bound = end_bound
    if series_end and series_end < upper_bound:
        upper_bound = series_end
    if stopped_at and stopped_at < upper_bound:
        upper_bound = stopped_at

    resolved_today_iso = today_iso or today_shanghai_iso()
    occ_map = series.get("occurrences") or {}

    def build_item(orig_iso):
        occ_meta = occ_map.get(orig_iso, {})
        status = occ_meta.get("status", "pending")
        if status == "deleted":
            return None
        effective_due = occ_meta.get("due_date") or orig_iso
        effective_title = occ_meta.get("title") or series["title"]
        effective_details = occ_meta.get("details") if occ_meta.get("details") is not None else series.get("details", "")

        t_state = occ_meta.get("tracking_state") or "active"
        snooze_until = occ_meta.get("snooze_until")
        last_reviewed_at = occ_meta.get("last_reviewed_at")

        return {
            "id": f"recurring_{series['id']}_{orig_iso}",
            "series_id": series["id"],
            "original_due_date": orig_iso,
            "due_date": effective_due,
            "due_str": effective_due,
            "due_ts": f"{effective_due}T23:59:59",
            "title": effective_title,
            "details": effective_details,
            "interval_weeks": interval_weeks,
            "repeat_label": "每周" if interval_weeks == 1 else "隔周",
            "is_recurring": True,
            "source": "custom",
            "source_type": "recurring",
            "category": "重复待办",
            "action_ref": f"recurring:{series['id']}:{orig_iso}",
            "done": status == "completed",
            "skipped": status == "skipped",
            "status": status,
            "commitment": "obligation",
            "active": not bool(series.get("deleted_at")),
            "tag_id": series.get("tag_id"),
            "tracking_state": t_state,
            "snooze_until": snooze_until,
            "last_reviewed_at": last_reviewed_at,
            "is_deferred": is_deferred(t_state, snooze_until, today_iso=resolved_today_iso),
            "completed_at": occ_meta.get("completed_at"),
            "skipped_at": occ_meta.get("skipped_at"),
            "series_created_at": series.get("created_at"),
        }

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

    # Include any earlier occurrences whose overridden due_date lands in [start_bound, end_bound]
    if start_bound is not None and occ_map:
        for orig_iso in sorted(occ_map):
            try:
                orig_date = date.fromisoformat(orig_iso)
            except ValueError:
                continue
            if orig_date >= current_due or orig_date > upper_bound:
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
    ref = f"recurring:{series['id']}:{orig_due_date}"
    occ_meta = (series.get("occurrences") or {}).get(orig_due_date, {})
    status = occ_meta.get("status", "pending")
    if status == "deleted":
        return None
    effective_due = occ_meta.get("due_date") or orig_due_date
    effective_title = occ_meta.get("title") or series["title"]
    effective_details = occ_meta.get("details") if occ_meta.get("details") is not None else series.get("details", "")

    t_state = occ_meta.get("tracking_state") or "active"
    snooze_until = occ_meta.get("snooze_until")
    last_reviewed_at = occ_meta.get("last_reviewed_at")
    resolved_today_iso = today_iso or today_shanghai_iso()

    return {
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
        "done": status == "completed",
        "skipped": status == "skipped",
        "status": status,
        "commitment": "obligation",
        "active": not bool(series.get("deleted_at")),
        "editable": True,
        "deletable": True,
        "can_complete": True,
        "tag_id": series.get("tag_id"),
        "tracking_state": t_state,
        "snooze_until": snooze_until,
        "last_reviewed_at": last_reviewed_at,
        "is_deferred": is_deferred(t_state, snooze_until, today_iso=resolved_today_iso),
        "completed_at": occ_meta.get("completed_at"),
        "skipped_at": occ_meta.get("skipped_at"),
        "updated_at": occ_meta.get("updated_at") or series.get("updated_at"),
        "created_at": series.get("created_at"),
        "series_created_at": series.get("created_at"),
    }

