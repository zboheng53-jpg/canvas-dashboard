"""Per-user course cache and simple schedule-item storage."""
from storage import locked_json_update, read_json_file
from time_semantics import compute_week_num, normalize_semester_monday, now_utc_iso
import user_paths
from action_contract import check_version, fingerprint, replay


def _courses_file(username): return user_paths.user_dir(username) / "course_schedule.json"
def _items_file(username): return user_paths.user_dir(username) / "schedule_items.json"


def _emit_ledger(username, entity_type, action, entity_id, payload=None, *, actor="web"):
    try:
        import agent_ledger
        emit = getattr(agent_ledger, "record_entity_event", None)
        if emit:
            emit(username, entity_type, action, entity_id, payload, actor=actor)
    except Exception:
        pass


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
    default = {"term": "", "semester_start": "", "updated_at": None, "courses": []}
    payload = {"term": term, "semester_start": normalized_start, "updated_at": updated_at, "courses": courses}
    locked_json_update(_courses_file(username), default, lambda _data: payload)
    _emit_ledger(username, "timetable", "updated", "courses", {
        "term": term, "semester_start": normalized_start, "course_count": len(courses),
    }, actor=actor)
    return True


def clear_courses(username, *, actor="web"):
    default = {"term": "", "semester_start": "", "updated_at": None, "courses": []}
    locked_json_update(_courses_file(username), default, lambda _data: {"term": "", "semester_start": "", "updated_at": None, "courses": []})
    _emit_ledger(username, "timetable", "cleared", "courses", {}, actor=actor)
    return True


def delete_course(username, course_identifier, *, actor="web"):
    default = {"term": "", "semester_start": "", "updated_at": None, "courses": []}
    found = {"value": False, "course_name": None}
    target = str(course_identifier)
    def update(data):
        courses = data.get("courses", [])
        new_courses = []
        for idx, course in enumerate(courses):
            cid = str(course.get("id") or course.get("code") or "")
            cname = str(course.get("name") or "")
            if not found["value"] and (cid == target or cname == target or str(idx) == target):
                found["value"] = True
                found["course_name"] = cname or cid
                continue
            new_courses.append(course)
        data["courses"] = new_courses
        if not new_courses:
            data["term"] = ""
            data["semester_start"] = ""
            data["updated_at"] = None
        return data
    locked_json_update(_courses_file(username), default, update)
    if found["value"]:
        _emit_ledger(username, "timetable", "course_deleted", target, {"course": found["course_name"]}, actor=actor)
    return found["value"]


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
    created = {}
    was_created = {"value": False}
    def update(data):
        data.setdefault("recurring", []); data.setdefault("one_off", [])
        # Match idempotency keys issued by the old standalone schedule API.
        request_payload = {"action_ref": None, **item}
        existing = replay(data[key], request_payload)
        if existing:
            created.update(existing)
            return data
        entry = dict(item)
        entry["id"] = max(data.get(f"next_{key}_id", 1), _next_id(data[key]))
        data[f"next_{key}_id"] = entry["id"] + 1
        entry["updated_at"] = now_utc_iso()
        entry["request_fingerprint"] = fingerprint(request_payload)
        data[key].append(entry)
        created.update(entry)
        was_created["value"] = True
        return data
    locked_json_update(_items_file(username), {"recurring": [], "one_off": []}, update)
    view = _item_view(created)
    if was_created["value"]:
        _emit_ledger(username, "schedule_item", "created", f"{key}:{view['id']}", {
            "kind": key,
            "title": view.get("title"),
            "date": view.get("date"),
            "weekday": view.get("weekday"),
            "start_time": view.get("start_time"),
            "end_time": view.get("end_time"),
            "location": view.get("location"),
        }, actor=actor)
    return view


def update_item(username, kind, item_id, changes, *, actor="web"):
    key = "recurring" if kind == "recurring" else "one_off"; updated = {}
    def update(data):
        for item in data.get(key, []):
            if item.get("id") == item_id:
                check_version(item, changes)
                item.update({k: v for k, v in changes.items() if k not in ("expected_updated_at", "request_id")})
                item["updated_at"] = now_utc_iso()
                updated.update(item)
                break
        return data
    locked_json_update(_items_file(username), {"recurring": [], "one_off": []}, update)
    if not updated:
        return None
    view = _item_view(updated)
    _emit_ledger(username, "schedule_item", "updated", f"{key}:{item_id}", {
        "kind": key,
        "title": view.get("title"),
        "date": view.get("date"),
        "weekday": view.get("weekday"),
        "start_time": view.get("start_time"),
        "end_time": view.get("end_time"),
        "location": view.get("location"),
    }, actor=actor)
    return view


def delete_item(username, kind, item_id, *, actor="web"):
    key = "recurring" if kind == "recurring" else "one_off"; found = {"value": False, "title": None}
    def update(data):
        original = data.get(key, [])
        remaining = []
        for item in original:
            if item.get("id") == item_id and not found["value"]:
                found["value"] = True
                found["title"] = item.get("title") or "日程"
                continue
            remaining.append(item)
        data[key] = remaining
        return data
    locked_json_update(_items_file(username), {"recurring": [], "one_off": []}, update)
    if found["value"]:
        _emit_ledger(username, "schedule_item", "deleted", f"{key}:{item_id}", {
            "kind": key,
            "title": found["title"],
        }, actor=actor)
    return found["value"]


def today_entries(username, today, semester_start, cache=None, items=None):
    cache = load_courses(username) if cache is None else cache
    items = load_items(username) if items is None else items
    timed, deadlines = [], []
    week = 0
    if semester_start:
        try:
            week = compute_week_num(today, semester_start)
        except (TypeError, ValueError):
            week = 0
    for course_index, course in enumerate(cache.get("courses", [])):
        for session_index, session in enumerate(course.get("sessions", [])):
            in_dates = session.get("date_start") and session.get("date_end") and session["date_start"] <= today.isoformat() <= session["date_end"]
            valid_week = session.get("weekday") == today.weekday() and (week > 0 if semester_start else True) and (not session.get("weeks") or week in session["weeks"])
            parity = session.get("parity")
            if parity == "odd" and (week <= 0 or week % 2 == 0): valid_week = False
            if parity == "even" and (week <= 0 or week % 2 != 0): valid_week = False
            if in_dates if session.get("date_start") and session.get("date_end") else valid_week:
                timed.append({"kind": "course", "uid": f"course-{course_index}-{session_index}", "course_index": course_index, "session": session, "course": course, "title": course.get("name", "课程"), "location": session.get("location") or course.get("location", ""), "start_time": session["start_time"], "end_time": session["end_time"]})
    for item in items.get("recurring", []):
        today_iso = today.isoformat()
        in_range = (not item.get("start_date") or item["start_date"] <= today_iso) and (not item.get("end_date") or today_iso <= item["end_date"])
        if item.get("enabled", True) and in_range and item.get("weekday") == today.weekday() and today_iso not in item.get("skipped_dates", []):
            timed.append({**item, "kind": "recurring", "uid": f"recurring-{item['id']}"})
    for item in items.get("one_off", []):
        if item.get("date") == today.isoformat():
            timed.append({**item, "kind": "one_off", "uid": f"one_off-{item['id']}"})
    timed.sort(key=lambda item: (item["start_time"], item["end_time"], item["title"]))
    return {"timed": timed, "deadlines": deadlines, "term": cache.get("term", ""), "updated_at": cache.get("updated_at")}
