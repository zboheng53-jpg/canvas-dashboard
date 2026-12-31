"""Deadline reminders for opt-in Agent polls. The caller owns the checkpoint."""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
import os
import re
from threading import Lock

from time_semantics import SHANGHAI_TZ


# Keep only a known empty time range per projection, never task contents.
_empty_ranges = OrderedDict()
_range_lock = Lock()
_PERSONAL_FILES = {"custom_todos.json", "projects.json", "recurring_todos.json"}


def projection_key(directory, personal, day, platforms):
    names = {f"{source}_{kind}.json" for source in platforms for kind in ("cache", "state")}
    if personal:
        names.update(_PERSONAL_FILES)
    versions = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name in names:
                    stat = entry.stat()
                    versions.append((entry.name, stat.st_mtime_ns, stat.st_size, stat.st_ino))
    except OSError:
        return None
    return directory, personal, day, tuple(sorted(versions))


def _remember_range(key, start, end):
    if key is None:
        return
    with _range_lock:
        _empty_ranges[key] = (start, end)
        _empty_ranges.move_to_end(key)
        if len(_empty_ranges) > 256:
            _empty_ranges.popitem(last=False)


@dataclass(frozen=True)
class Checkpoint:
    checked_at: datetime
    covered_until: datetime
    sequence: int

    def attach(self, cursor):
        return f"{cursor}~{int(self.checked_at.timestamp())}.{int(self.covered_until.timestamp())}.{self.sequence}"


def split_cursor(cursor, now):
    """Leave invalid cursors intact so the ledger requests a fresh overview."""
    if not cursor or "~" not in cursor:
        return cursor, None
    ledger, _, suffix = cursor.partition("~")
    match = re.fullmatch(r"([0-9]{1,11})\.([0-9]{1,11})\.([0-9]{1,18})", suffix)
    if not match or not re.fullmatch(r"[^:]+:[0-9]{1,18}", ledger):
        return cursor, None
    checked, covered, seq = map(int, match.groups())
    if checked > now.timestamp() or not checked <= covered <= checked + 7 * 86400 or seq > position(ledger):
        return cursor, None
    return ledger, Checkpoint(
        datetime.fromtimestamp(checked, SHANGHAI_TZ), datetime.fromtimestamp(covered, SHANGHAI_TZ), seq,
    )


def position(cursor):
    return int(cursor.rsplit(":", 1)[1])


def in_quiet_hours(now, prefs):
    start, end = prefs["quiet_start"], prefs["quiet_end"]
    clock = now.strftime("%H:%M")
    if start > end:
        return clock >= start or clock < end
    return start <= clock < end


def _new_deadlines(events):
    """Catch tasks that became actionable inside an already covered window."""
    for event in events:
        kind = event["type"]
        if event.get("new_pending_ref"):
            yield event["new_pending_ref"]
        returned = event.get("old_remote_status") == "submitted" and event.get("remote_status") == "pending"
        if returned or event.get("deadline_changed") or kind in {"deadline_changed", "assignment_added", "custom_todo_created"}:
            yield event.get("canonical_ref")


def due_reminders(rows, prefs, credibility, previous, now, events, cursor, *, projection):
    """Advance the time window once per completed, non-quiet poll."""
    through = now + timedelta(minutes=prefs["reminder_minutes"])
    # Reducing the lead time must not repeat reminders when the shorter window catches up.
    covered = max(through, previous.covered_until) if previous else through
    checkpoint = Checkpoint(now, covered, position(cursor))
    if previous and previous.sequence == checkpoint.sequence and previous.checked_at.date() == now.date():
        with _range_lock:
            gap = _empty_ranges.get(projection)
        if gap and previous.covered_until >= gap[0] and (gap[1] is None or through < gap[1]):
            return [], checkpoint

    changed = set(_new_deadlines(events))
    reminders = {}
    next_due = None
    for row in rows:
        deadline = row.get("deadline")
        if not deadline or row["task_status"] != "pending" or row["is_deferred"]:
            continue
        if row.get("remote_status") == "submitted":
            continue
        due = datetime.fromisoformat(deadline["effective_at"])
        if due > through:
            if next_due is None or due < next_due:
                next_due = due
            continue
        ref = row["canonical_ref"]
        if previous is None:
            # A first poll covers the open window, never an entire overdue backlog.
            if due < now:
                continue
        elif due <= previous.covered_until:
            woke = row.get("surfaced_from_snooze") and (
                previous.checked_at.date().isoformat() < (row.get("snooze_until") or "") <= now.date().isoformat()
            )
            if not woke and ref not in changed:
                continue
        source = row["source"]
        reminder = {
            "canonical_ref": ref,
            "source": source,
            "title": row["title"],
            "course": row.get("course"),
            "deadline": deadline,
            "past_due": due < now,
        }
        if source in credibility["platforms"]:
            status = row.get("remote_status", "unknown")
            reminder["remote_status"] = status
            reminder["requires_verification"] = (
                status == "unknown" or row.get("retained_after_upstream_drop", False)
                or not credibility["platforms"][source]["is_confirmed"]
            )
        reminders[ref] = reminder
    _remember_range(projection, through, next_due)
    ordered = sorted(reminders.values(), key=lambda r: (r["deadline"]["effective_at"], r["canonical_ref"]))
    return ordered, checkpoint
