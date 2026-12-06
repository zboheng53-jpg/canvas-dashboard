"""One date-range projection for the homepage, week planner and Agent API."""
from datetime import timedelta

import schedule_store


def build(username, start, end, semester_start, actions):
    courses = schedule_store.load_courses(username)
    semester_start = courses.get("semester_start") or semester_start
    items = schedule_store.load_items(username)
    days = []

    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        day_iso = day.isoformat()
        result = schedule_store.today_entries(username, day, semester_start, courses, items)
        timed = [{**event, "date": day_iso} for event in result["timed"]]
        deadlines = []
        for action in actions:
            if not action.get("active", True):
                continue
            if action.get("due_date") == day_iso:
                deadlines.append({**action, "action_ref": action["ref"], "kind": "deadline", "date": day_iso})
        timed.sort(key=lambda event: (event["start_time"], event["title"]))
        days.append({"date": day_iso, "timed": timed, "deadlines": deadlines, "planned": []})
    unscheduled = [a for a in actions if not a["done"] and a.get("active", True)]
    unscheduled.sort(key=lambda a: (not a.get("highlighted"), a.get("due_date") or "9999", a["title"]))
    return {"start": start.isoformat(), "end": end.isoformat(), "days": days,
            "unscheduled": unscheduled, "term": courses.get("term", ""),
            "updated_at": courses.get("updated_at")}


def focus(actions, day):
    """Project focus derived from task dates."""
    target = day.isoformat()
    pending = [
        action for action in actions
        if (action["source"] == "project" or action.get("track_id") is not None)
        and not action["done"]
        and action.get("active", True)
        and not action.get("is_deferred")
    ]
    pending.sort(key=lambda action: (action.get("due_date") or "9999", action["ref"]))
    return {"date": target,
            "today": [action for action in pending if action.get("highlighted") or action.get("due_date") == target],
            "overdue": [action for action in pending if (action.get("due_date") or "9999") < target],
            "previous": [], "candidates": []}
