"""Compact overview of platform changes. The web reader has its own per-account cursor."""
import re

import agent_ledger
import auth
from action_contract import platform_action_ref
from storage import JsonFileCorruptionError, locked_json_update, read_json_file, write_json_file
from sync_credibility import PLATFORMS
from time_semantics import parse_due
from user_paths import user_dir


_CURSOR = re.compile(r"(?:initial:0|[0-9a-f]{32}:[0-9]{1,18})")
_RANK = {"earlier": 0, "returned": 1, "assigned": 2, "added": 3, "later": 4, "removed_due": 5, "updated": 6}
_CLOSED = ("assignment_removed", "assignment_completed", "assignment_ignored")
_TYPES = (*_CLOSED, "assignment_added", "deadline_changed", "assignment_changed")


def _path(username):
    return user_dir(username) / "academic_changes_seen.json"


def _valid_cursor(value):
    return isinstance(value, str) and _CURSOR.fullmatch(value) is not None


def valid_receipt(data):
    return (
        isinstance(data, dict) and _valid_cursor(data.get("cursor"))
        and isinstance(data.get("refs"), list) and len(data["refs"]) <= agent_ledger.MAX_EVENTS
        and all(isinstance(ref, str) for ref in data["refs"])
    )


def _window(username):
    state, unrecovered = agent_ledger.read_change_window(username)
    if unrecovered:
        raise agent_ledger.LedgerWriteError("Ledger recovery incomplete")
    return state["epoch"] or "initial", state["sequence"], state["events"]


def ensure_baseline(username):
    """Establish a baseline once, before bootstrap schedules any background refresh."""
    path = _path(username)
    if path.exists():
        return
    with auth.account_operation(username):
        if not path.exists():
            epoch, end, _ = _window(username)
            write_json_file(path, {"cursor": f"{epoch}:{end}"})


def _pending(state, path, epoch, end, events):
    if not isinstance(state, dict) or not _valid_cursor(state.get("cursor")):
        raise JsonFileCorruptionError(path)
    previous_epoch, previous = state["cursor"].split(":")
    position = int(previous)
    unread = state.get("unread", [])
    if not isinstance(unread, list) or any(type(n) is not int or not 0 < n <= position for n in unread):
        raise JsonFileCorruptionError(path)
    reset = previous_epoch not in ("initial", epoch) or position > end
    if reset:
        # A ledger reset starts a new window. Keep showing subsequent syncs.
        position, unread = 0, []
    oldest = events[0]["seq"] if events else end + 1
    incomplete = reset or position < oldest - 1 or any(n < oldest for n in unread)
    unread = set(unread)
    pending = []
    for event in events:
        if event["seq"] <= position and event["seq"] not in unread:
            continue
        source = event.get("source")
        key = event.get("canonical_ref") or event.get("id")
        if source in PLATFORMS and event.get("type") in _TYPES and key:
            pending.append((platform_action_ref(source, key), event))
    return pending, incomplete, position


def acknowledge(username, cursor, refs):
    """Only retire the displayed rows, even if other sources are hidden or late."""
    path = _path(username)
    shown = set(refs)
    with auth.account_operation(username):
        epoch, end, events = _window(username)
        incoming_epoch, position = cursor.split(":")
        position = int(position)
        if incoming_epoch != epoch or position > end:
            return False

        def advance(state):
            pending, _, previous = _pending(state, path, epoch, end, events)
            through = max(previous, position)
            batch = [(ref, ev) for ref, ev in pending if ev["seq"] <= through]
            active = {item["ref"] for item in _merge(batch)}
            # Keep only sequence numbers, bounded by the ledger. Never copy titles or IDs.
            unread = [
                ev["seq"] for ref, ev in batch
                if ref in active and (ref not in shown or ev["seq"] > position)
            ]
            return {"cursor": f"{epoch}:{through}", "unread": unread}

        locked_json_update(path, None, advance)
        return True


def _merge(events):
    # Only references and platform deadlines travel alongside the existing todo rows.
    grouped = {}
    for ref, event in events:
        kind = event["type"]
        if kind in _CLOSED or event.get("remote_status") == "submitted":
            grouped.pop(ref, None)
            continue
        row = grouped.setdefault(ref, {})
        row["seq"] = event["seq"]
        if kind == "assignment_added":
            row["added"] = True
        if kind == "deadline_changed":
            row.setdefault("before", event.get("old_due_at"))
            row["after"] = event.get("due_at")
        if event.get("old_remote_status") == "submitted" and event.get("remote_status") == "pending":
            row["returned"] = True
        if kind == "assignment_changed" and "old_remote_status" not in event:
            row["updated"] = True

    changes = []
    for ref, row in grouped.items():
        kind = next((k for k in ("returned", "added", "updated") if row.get(k)), None)
        item = {"ref": ref}
        if "before" in row and not row.get("added"):
            old, new = parse_due(row["before"]), parse_due(row["after"])
            if old.effective_dt != new.effective_dt:
                if not old.effective_dt:
                    kind = "assigned"
                elif not new.effective_dt:
                    kind = "removed_due"
                else:
                    kind = "earlier" if new.effective_dt < old.effective_dt else "later"
                item.update(before=old.due_display, after=new.due_display)
        if kind:
            changes.append((_RANK[kind], -row["seq"], {**item, "kind": kind}))
    return [item for _, _, item in sorted(changes)]


def summary(username):
    path = _path(username)
    state = read_json_file(path, None)
    epoch, end, events = _window(username)
    pending, incomplete, _ = _pending(state, path, epoch, end, events)
    return {"cursor": f"{epoch}:{end}", "items": _merge(pending), "incomplete": incomplete}
