"""Per-user course cache and simple schedule-item storage."""
import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
import inspect
import json
from storage import locked_json_update, read_json_file
from time_semantics import compute_week_num, normalize_semester_monday, now_utc_iso
import tx_wal
import user_paths
from action_contract import check_version, fingerprint, replay


_COURSES_DEFAULT = {"term": "", "semester_start": "", "updated_at": None, "courses": []}


def _courses_file(username): return user_paths.user_dir(username) / "course_schedule.json"
def _items_file(username): return user_paths.user_dir(username) / "schedule_items.json"


def _doc_hash(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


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


def _emit_ledger(username, entity_type, action, entity_id, payload=None, *, actor="web", tx_id=None, event_id=None):
    import agent_ledger
    agent_ledger.emit_entity_event(
        username, entity_type, action, entity_id, payload, actor=actor, tx_id=tx_id, event_id=event_id
    )


def _apply_schedule_ledger(ctx: tx_wal.TxContext):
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


def _apply_schedule_primary(ctx: tx_wal.TxContext):
    sub_op = ctx.payload["sub_op"]
    if sub_op in ("courses_save", "courses_clear", "course_delete"):
        pre_hash = ctx.payload["pre_hash"]
        post_doc = copy.deepcopy(ctx.payload["post_doc"])
        post_hash = ctx.payload["post_hash"]

        def apply_courses(data):
            cur_hash = _doc_hash(data)
            if cur_hash == post_hash:
                return data
            if cur_hash != pre_hash:
                return data
            return copy.deepcopy(post_doc)

        locked_json_update(_courses_file(ctx.username), copy.deepcopy(_COURSES_DEFAULT), apply_courses)
        return True

    if sub_op == "item_create":
        key = ctx.payload["key"]
        entry = copy.deepcopy(ctx.payload["entry"])

        def apply_create(data):
            data.setdefault("recurring", [])
            data.setdefault("one_off", [])
            if any(it.get("id") == entry["id"] for it in data[key]):
                return data
            req_id = entry.get("request_id")
            if req_id and any(it.get("request_id") == req_id for it in data[key]):
                return data
            data[key].append(copy.deepcopy(entry))
            data[f"next_{key}_id"] = max(data.get(f"next_{key}_id", 1), entry["id"] + 1)
            return data

        locked_json_update(_items_file(ctx.username), {"recurring": [], "one_off": []}, apply_create)
        return _item_view(entry)

    if sub_op == "item_update":
        key = ctx.payload["key"]
        post_item = copy.deepcopy(ctx.payload["post_item"])
        item_id = post_item["id"]
        expected_ts = (ctx.expected_version or {}).get("expected_updated_at")
        post_ts = post_item["updated_at"]

        def apply_update(data):
            for idx, item in enumerate(data.get(key, [])):
                if item.get("id") == item_id:
                    if item.get("updated_at") == post_ts:
                        return data
                    if expected_ts is not None and item.get("updated_at") != expected_ts:
                        return data
                    data[key][idx] = copy.deepcopy(post_item)
                    break
            return data

        locked_json_update(_items_file(ctx.username), {"recurring": [], "one_off": []}, apply_update)
        return _item_view(post_item)

    if sub_op == "item_delete":
        key = ctx.payload["key"]
        item_id = ctx.payload["item_id"]

        def apply_delete(data):
            data[key] = [item for item in data.get(key, []) if item.get("id") != item_id]
            return data

        locked_json_update(_items_file(ctx.username), {"recurring": [], "one_off": []}, apply_delete)
        return True

    raise ValueError(f"Unsupported schedule sub_op: {sub_op}")


def _is_schedule_primary_applied(ctx: tx_wal.TxContext) -> bool:
    sub_op = ctx.payload["sub_op"]
    if sub_op in ("courses_save", "courses_clear", "course_delete"):
        cur = read_json_file(_courses_file(ctx.username), copy.deepcopy(_COURSES_DEFAULT))
        return _doc_hash(cur) == ctx.payload["post_hash"]
    key = ctx.payload["key"]
    data = read_json_file(_items_file(ctx.username), {"recurring": [], "one_off": []})
    rows = data.get(key, [])
    if sub_op == "item_create":
        return any(it.get("id") == ctx.payload["entry"]["id"] for it in rows)
    if sub_op == "item_update":
        item_id = ctx.payload["post_item"]["id"]
        post_ts = ctx.payload["post_item"]["updated_at"]
        return any(it.get("id") == item_id and it.get("updated_at") == post_ts for it in rows)
    if sub_op == "item_delete":
        return all(it.get("id") != ctx.payload["item_id"] for it in rows)
    return False


tx_wal.register_handler(
    "schedule_mutation",
    tx_wal.TxHandler(
        apply_primary=_apply_schedule_primary,
        is_primary_applied=_is_schedule_primary_applied,
        apply_ledger=_apply_schedule_ledger,
    ),
)


def load_courses(username):
    return read_json_file(_courses_file(username), {"term": "", "semester_start": "", "updated_at": None, "courses": []})


def save_courses(username, term, semester_start, courses, updated_at, *, actor="web"):
    if not courses:
        return False
    normalized_start = semester_start
    if semester_start:
        try:
            normalized_start = normalize_semester_monday(semester_start).isoformat()
        except (TypeError, ValueError):
            normalized_start = semester_start

    def plan():
        current = read_json_file(_courses_file(username), copy.deepcopy(_COURSES_DEFAULT))
        post_doc = {"term": term, "semester_start": normalized_start, "updated_at": updated_at, "courses": copy.deepcopy(courses)}
        return tx_wal.TxPlan(
            payload={
                "sub_op": "courses_save",
                "pre_hash": _doc_hash(current),
                "post_doc": post_doc,
                "post_hash": _doc_hash(post_doc),
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "timetable",
                "action": "updated",
                "entity_id": "courses",
                "payload": {"term": term, "semester_start": normalized_start, "course_count": len(courses)},
                "actor": actor,
            }],
            expected_version={
                "entity_file": "course_schedule.json",
                "entity_key": "courses",
                "expected_updated_at": current.get("updated_at"),
                "post_updated_at": updated_at,
            },
            recovery_info={"primary_file": "course_schedule.json", "secondary_files": [], "ledger_required": True},
            result=True,
        )

    return bool(tx_wal.execute_tx(username, "schedule_mutation", plan_fn=plan))


def clear_courses(username, *, actor="web"):
    def plan():
        current = read_json_file(_courses_file(username), copy.deepcopy(_COURSES_DEFAULT))
        post_doc = copy.deepcopy(_COURSES_DEFAULT)
        return tx_wal.TxPlan(
            payload={
                "sub_op": "courses_clear",
                "pre_hash": _doc_hash(current),
                "post_doc": post_doc,
                "post_hash": _doc_hash(post_doc),
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "timetable",
                "action": "cleared",
                "entity_id": "courses",
                "payload": {},
                "actor": actor,
            }],
            expected_version={
                "entity_file": "course_schedule.json",
                "entity_key": "courses",
                "expected_updated_at": current.get("updated_at"),
                "post_updated_at": None,
            },
            recovery_info={"primary_file": "course_schedule.json", "secondary_files": [], "ledger_required": True},
            result=True,
        )

    return bool(tx_wal.execute_tx(username, "schedule_mutation", plan_fn=plan))


def delete_course(username, course_identifier, *, actor="web"):
    target = str(course_identifier)

    def plan():
        current = read_json_file(_courses_file(username), copy.deepcopy(_COURSES_DEFAULT))
        courses = current.get("courses", [])
        found = False
        course_name = None
        new_courses = []
        for idx, course in enumerate(courses):
            cid = str(course.get("id") or course.get("code") or "")
            cname = str(course.get("name") or "")
            if not found and (cid == target or cname == target or str(idx) == target):
                found = True
                course_name = cname or cid
                continue
            new_courses.append(course)
        if not found:
            return tx_wal.TxPlan(payload={}, result=False, skip=True)
        post_doc = copy.deepcopy(current)
        post_doc["courses"] = new_courses
        if not new_courses:
            post_doc["term"] = ""
            post_doc["semester_start"] = ""
            post_doc["updated_at"] = None
        return tx_wal.TxPlan(
            payload={
                "sub_op": "course_delete",
                "pre_hash": _doc_hash(current),
                "post_doc": post_doc,
                "post_hash": _doc_hash(post_doc),
            },
            ledger_events=[{
                "kind": "entity",
                "entity_type": "timetable",
                "action": "course_deleted",
                "entity_id": target,
                "payload": {"course": course_name},
                "actor": actor,
            }],
            recovery_info={"primary_file": "course_schedule.json", "secondary_files": [], "ledger_required": True},
            result=True,
        )

    return bool(tx_wal.execute_tx(username, "schedule_mutation", plan_fn=plan))


def load_items(username):
    stored = read_json_file(_items_file(username), {"recurring": [], "one_off": []})
    return {kind: [_item_view(item) for item in stored.get(kind, [])]
            for kind in ("recurring", "one_off")}


def _item_view(item):
    # Existing titles and exceptions belong to the time block. Keep old
    # reference and check-in records on disk for history and rollback.
    view = {key: value for key, value in item.items()
            if key not in {"action_ref", "occurrence_done", "completed_dates"}}
    view["title"] = view.get("title") or "日程"
    return view


def _next_id(items):
    return max((int(item.get("id", 0)) for item in items if str(item.get("id", "")).isdigit()), default=0) + 1


def create_item(username, kind, item, *, actor="web"):
    key = "recurring" if kind == "recurring" else "one_off"

    def plan():
        data = read_json_file(_items_file(username), {"recurring": [], "one_off": []})
        data.setdefault("recurring", [])
        data.setdefault("one_off", [])
        # Match idempotency keys issued by the old standalone schedule API.
        request_payload = {"action_ref": None, **item}
        existing = replay(data[key], request_payload)
        if existing:
            return tx_wal.TxPlan(payload={}, result=_item_view(existing), skip=True)
        entry = copy.deepcopy(item)
        entry["id"] = max(data.get(f"next_{key}_id", 1), _next_id(data[key]))
        entry["updated_at"] = now_utc_iso()
        entry["request_fingerprint"] = fingerprint(request_payload)
        view = _item_view(entry)
        return tx_wal.TxPlan(
            payload={"sub_op": "item_create", "key": key, "entry": entry},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "schedule_item",
                "action": "created",
                "entity_id": f"{key}:{view['id']}",
                "payload": {
                    "kind": key,
                    "title": view.get("title"),
                    "date": view.get("date"),
                    "weekday": view.get("weekday"),
                    "start_time": view.get("start_time"),
                    "end_time": view.get("end_time"),
                    "location": view.get("location"),
                },
                "actor": actor,
            }],
            expected_version={
                "entity_file": "schedule_items.json",
                "entity_key": f"{key}:{entry['id']}",
                "expected_updated_at": None,
                "post_updated_at": entry["updated_at"],
            },
            recovery_info={"primary_file": "schedule_items.json", "secondary_files": [], "ledger_required": True},
            result=view,
        )

    return tx_wal.execute_tx(username, "schedule_mutation", plan_fn=plan)


def update_item(username, kind, item_id, changes, *, actor="web"):
    key = "recurring" if kind == "recurring" else "one_off"

    def plan():
        data = read_json_file(_items_file(username), {"recurring": [], "one_off": []})
        target = next((item for item in data.get(key, []) if item.get("id") == item_id), None)
        if target is None:
            return tx_wal.TxPlan(payload={}, result=None, skip=True)
        check_version(target, changes)
        expected_ts = target.get("updated_at")
        post_item = copy.deepcopy(target)
        post_item.update({k: v for k, v in changes.items() if k not in ("expected_updated_at", "request_id")})
        post_item["updated_at"] = _next_monotonic_iso(expected_ts, now_utc_iso())
        view = _item_view(post_item)
        return tx_wal.TxPlan(
            payload={"sub_op": "item_update", "key": key, "post_item": post_item},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "schedule_item",
                "action": "updated",
                "entity_id": f"{key}:{item_id}",
                "payload": {
                    "kind": key,
                    "title": view.get("title"),
                    "date": view.get("date"),
                    "weekday": view.get("weekday"),
                    "start_time": view.get("start_time"),
                    "end_time": view.get("end_time"),
                    "location": view.get("location"),
                },
                "actor": actor,
            }],
            expected_version={
                "entity_file": "schedule_items.json",
                "entity_key": f"{key}:{item_id}",
                "expected_updated_at": expected_ts,
                "post_updated_at": post_item["updated_at"],
            },
            recovery_info={"primary_file": "schedule_items.json", "secondary_files": [], "ledger_required": True},
            result=view,
        )

    return tx_wal.execute_tx(username, "schedule_mutation", plan_fn=plan)


def delete_item(username, kind, item_id, *, actor="web"):
    key = "recurring" if kind == "recurring" else "one_off"

    def plan():
        data = read_json_file(_items_file(username), {"recurring": [], "one_off": []})
        target = next((item for item in data.get(key, []) if item.get("id") == item_id), None)
        if target is None:
            return tx_wal.TxPlan(payload={}, result=False, skip=True)
        title = target.get("title") or "日程"
        return tx_wal.TxPlan(
            payload={"sub_op": "item_delete", "key": key, "item_id": item_id},
            ledger_events=[{
                "kind": "entity",
                "entity_type": "schedule_item",
                "action": "deleted",
                "entity_id": f"{key}:{item_id}",
                "payload": {"kind": key, "title": title},
                "actor": actor,
            }],
            expected_version={
                "entity_file": "schedule_items.json",
                "entity_key": f"{key}:{item_id}",
                "expected_updated_at": target.get("updated_at"),
                "post_updated_at": None,
            },
            recovery_info={"primary_file": "schedule_items.json", "secondary_files": [], "ledger_required": True},
            result=True,
        )

    return bool(tx_wal.execute_tx(username, "schedule_mutation", plan_fn=plan))


def course_occurs_on(session, day, semester_start):
    """Date ranges override teaching weeks for explicitly scheduled classes."""
    weekday = session.get("weekday")
    start, end = session.get("date_start"), session.get("date_end")
    if start and end:
        return weekday in (None, day.weekday()) and start <= day.isoformat() <= end
    if weekday != day.weekday():
        return False
    try:
        week = compute_week_num(day, semester_start) if semester_start else 0
    except (TypeError, ValueError):
        return False
    if (semester_start and week <= 0) or (session.get("weeks") and week not in session["weeks"]):
        return False
    if session.get("parity") == "odd":
        return week > 0 and week % 2 == 1
    if session.get("parity") == "even":
        return week > 0 and week % 2 == 0
    return True


def recurring_occurs_on(item, day):
    day_iso = day.isoformat()
    return (
        item.get("enabled", True) and item.get("weekday") == day.weekday()
        and (not item.get("start_date") or item["start_date"] <= day_iso)
        and (not item.get("end_date") or day_iso <= item["end_date"])
        and day_iso not in (item.get("skipped_dates") or [])
    )


def _weekly_dates(item, *, start=None, end=None):
    first = max(start or date.min, date.fromisoformat(item["start_date"]) if item.get("start_date") else date.min)
    last = min(end or date.max, date.fromisoformat(item["end_date"]) if item.get("end_date") else date.max)
    first_number = first.toordinal() + (item["weekday"] - first.weekday()) % 7
    for ordinal in range(first_number, last.toordinal() + 1, 7):
        day = date.fromordinal(ordinal)
        if recurring_occurs_on(item, day):
            yield day


def _recurring_meets_course(item, session, semester_start):
    if session.get("weekday") not in (None, item["weekday"]):
        return False
    start, end = session.get("date_start"), session.get("date_end")
    if start and end:
        return next(_weekly_dates(item, start=date.fromisoformat(start), end=date.fromisoformat(end)), None) is not None
    if session.get("weekday") is None:
        return False
    semester = normalize_semester_monday(semester_start) if semester_start else None
    weeks = session.get("weeks")
    if weeks:
        if semester is None:
            return False
        for week in weeks:
            if not isinstance(week, int) or week < 1:
                continue
            ordinal = semester.toordinal() + 7 * (week - 1) + item["weekday"]
            if ordinal > date.max.toordinal():
                continue
            day = date.fromordinal(ordinal)
            if recurring_occurs_on(item, day) and course_occurs_on(session, day, semester):
                return True
        return False
    if semester is None and session.get("parity") in ("odd", "even"):
        return False
    return any(course_occurs_on(session, day, semester) for day in _weekly_dates(item, start=semester))


def schedule_conflicts(username, kind, payload, ignore_id=None, *, semester_start=None):
    """Return actual overlapping occurrences using the same rules as the agenda."""
    candidate_date = date.fromisoformat(payload["date"]) if kind == "one_off" else None
    if candidate_date is None and not payload.get("enabled", True):
        return []
    courses = load_courses(username)
    semester_start = courses.get("semester_start") or semester_start
    items = load_items(username)
    conflicts = []

    def overlaps(item):
        return bool(item.get("start_time") and item.get("end_time")
                    and payload["start_time"] < item["end_time"] and item["start_time"] < payload["end_time"])

    for course in courses.get("courses", []):
        for session in course.get("sessions", []):
            if not overlaps(session):
                continue
            try:
                same_day = (
                    course_occurs_on(session, candidate_date, semester_start) if candidate_date is not None
                    else _recurring_meets_course(payload, session, semester_start)
                )
            except (TypeError, ValueError):
                same_day = False
            if same_day:
                conflicts.append({
                    "kind": "course", "title": course.get("name", "课程"),
                    "start_time": session["start_time"], "end_time": session["end_time"],
                    "location": session.get("location") or course.get("location", ""),
                })

    for other_kind in ("recurring", "one_off"):
        for item in items.get(other_kind, []):
            if (kind == other_kind and item.get("id") == ignore_id) or not overlaps(item):
                continue
            if other_kind == "one_off":
                try:
                    other_day = date.fromisoformat(item.get("date") or "")
                except ValueError:
                    continue
                same_day = other_day == candidate_date if candidate_date is not None else recurring_occurs_on(payload, other_day)
            elif candidate_date is not None:
                same_day = recurring_occurs_on(item, candidate_date)
            elif not item.get("enabled", True) or item.get("weekday") != payload["weekday"]:
                same_day = False
            else:
                try:
                    start = date.fromisoformat(item["start_date"]) if item.get("start_date") else None
                    end = date.fromisoformat(item["end_date"]) if item.get("end_date") else None
                    same_day = any(recurring_occurs_on(item, day) for day in _weekly_dates(payload, start=start, end=end))
                except (TypeError, ValueError):
                    same_day = False
            if same_day:
                fields = {key: item.get(key) for key in ("id", "title", "start_time", "end_time")}
                if other_kind == "one_off":
                    fields["date"] = item["date"]
                conflicts.append({"kind": other_kind, **fields, "location": item.get("location", "")})
    return conflicts


def today_entries(username, today, semester_start, cache=None, items=None):
    cache = load_courses(username) if cache is None else cache
    items = load_items(username) if items is None else items
    timed, deadlines = [], []
    for course_index, course in enumerate(cache.get("courses", [])):
        for session_index, session in enumerate(course.get("sessions", [])):
            if course_occurs_on(session, today, semester_start):
                timed.append({"kind": "course", "uid": f"course-{course_index}-{session_index}", "course_index": course_index, "session": session, "course": course, "title": course.get("name", "课程"), "location": session.get("location") or course.get("location", ""), "start_time": session["start_time"], "end_time": session["end_time"]})
    for item in items.get("recurring", []):
        if recurring_occurs_on(item, today):
            timed.append({**item, "kind": "recurring", "uid": f"recurring-{item['id']}"})
    for item in items.get("one_off", []):
        if item.get("date") == today.isoformat():
            timed.append({**item, "kind": "one_off", "uid": f"one_off-{item['id']}"})
    timed.sort(key=lambda item: (item["start_time"], item["end_time"], item["title"]))
    return {"timed": timed, "deadlines": deadlines, "term": cache.get("term", ""), "updated_at": cache.get("updated_at")}
