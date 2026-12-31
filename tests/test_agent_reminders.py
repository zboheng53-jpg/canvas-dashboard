"""Clock-driven deadline checks through the same endpoints used by a polling Agent."""
from datetime import datetime, timedelta

import pytest

import agent_ledger
import agent_refresh
import haoke_client
import platform_sync
import recurring_todo_store
import user_paths
from routes import agent_v2
from storage import write_json_file
from test_action_workspace import workspace
from test_agent_v2 import _age_complete_sync, issue, mcp_changes, tool


@pytest.fixture
def clock(monkeypatch, test_now):
    class Clock(datetime):
        current = test_now

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(agent_v2, "datetime", Clock)
    monkeypatch.setattr(recurring_todo_store, "today_shanghai", lambda: Clock.current.date())
    return Clock


def publish(rows):
    write_json_file(user_paths.user_dir("alice") / "haoke_cache.json", rows)
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)


def task(number, due, **kwargs):
    return {
        "id": number, "title": f"报告{number}", "course": "自动控制",
        "remote_status": "pending", "due_ts": due.isoformat() if due else None, **kwargs,
    }


def start(client, headers, mode="read", **preferences):
    token = issue(client, headers, mode=mode)["token"]
    saved = tool(client, token, "save_preferences", {"reminder_minutes": 60, **preferences})
    assert saved.status_code == 200
    return token, tool(client, token, "get_overview").get_json()["cursor"]


def poll(client, token, cursor, **kwargs):
    return mcp_changes(client, token, cursor=cursor, compact=True, include_reminders=True, **kwargs)


def test_clock_alone_triggers_once_with_replayable_cursor(workspace, clock):
    client, headers = workspace
    due = clock.current + timedelta(minutes=75)
    publish([task(1, due)])
    token, cursor = start(client, headers, course_priorities={"自动控制": "high"})
    first, _ = poll(client, token, cursor)
    assert first["compact"] and not first.get("reminders")
    clock.current += timedelta(minutes=15)
    legacy, _ = mcp_changes(client, token, cursor=cursor, compact=True)
    assert legacy["compact"] and legacy["cursor"] == cursor
    page, text = poll(client, token, first["cursor"])
    assert not page["has_changes"] and page["events"] == [] and "compact" not in page
    reminder, = page["reminders"]
    assert reminder["canonical_ref"] == "haoke:1"
    assert reminder["priority"] == "high" and not reminder["requires_verification"]
    assert reminder["deadline"]["effective_at"] == due.isoformat()
    assert "截止提醒" in text and "报告1" in text and "保持静默" not in text

    retry = tool(client, token, "list_changes", {
        "cursor": first["cursor"], "compact": True, "include_reminders": True,
    }).get_json()
    assert retry["reminders"] == page["reminders"]
    clock.current += timedelta(minutes=15)
    empty, _ = poll(client, token, page["cursor"])
    assert empty["compact"] and not empty.get("reminders")
    assert not agent_ledger.changes("alice", cursor)["events"]


def test_reminder_and_stale_source_share_one_poll_and_one_retry(workspace, clock, monkeypatch):
    client, headers = workspace
    publish([task(1, clock.current + timedelta(minutes=70))])
    token, cursor = start(client, headers)
    initial, _ = poll(client, token, cursor)
    clock.current += timedelta(minutes=10)
    _age_complete_sync("canvas", 7)
    calls = []
    monkeypatch.setattr(agent_refresh, "_starters", lambda: {
        "canvas": lambda user: calls.append(user) or True,
    })
    page, text = poll(client, token, initial["cursor"])
    assert calls == ["alice"]
    assert not page["has_changes"] and "compact" not in page
    assert page["refresh_check"]["triggered"] == ["canvas"]
    assert page["sync_alerts"]["canvas"]["incident_id"]
    assert page["reminders"][0]["canonical_ref"] == "haoke:1"
    assert "已排入后台刷新队列" in text and "报告1" in text and "保持静默" not in text


def test_quiet_hours_defer_until_wake_and_recheck_submission(workspace, clock):
    client, headers = workspace
    clock.current = clock.current.replace(hour=22, minute=59)
    due = clock.current + timedelta(hours=2)
    publish([task(1, due), task(2, due), task(3, due)])
    token, cursor = start(client, headers, quiet_start="23:00", quiet_end="07:30")
    before, _ = poll(client, token, cursor)
    clock.current = due
    night, _ = poll(client, token, before["cursor"])
    assert "reminders" not in night
    publish([task(1, due), task(2, due, remote_status="submitted"), task(3, due + timedelta(days=1))])
    clock.current = due.replace(hour=7, minute=29)
    updated, _ = poll(client, token, night["cursor"])
    assert updated["has_changes"] and "reminders" not in updated
    clock.current += timedelta(minutes=1)
    morning, text = poll(client, token, updated["cursor"])
    reminder, = morning["reminders"]
    assert reminder["canonical_ref"] == "haoke:1" and reminder["past_due"]
    assert "已过截止" in text and "保持静默" not in text
    assert not poll(client, token, morning["cursor"])[0].get("reminders")


@pytest.mark.parametrize("reason", ["quiet", "paging"])
def test_first_check_defers_only_deadlines_still_open_at_start(workspace, clock, reason):
    client, headers = workspace
    publish([
        task(1, clock.current - timedelta(minutes=5)),
        task(2, clock.current),
        task(3, clock.current + timedelta(minutes=5)),
    ])
    prefs = {"quiet_start": "12:00", "quiet_end": "12:10"} if reason == "quiet" else {}
    token, cursor = start(client, headers, **prefs)
    if reason == "paging":
        for count in (1, 2):
            agent_ledger.record_entity_event("alice", "timetable", "updated", "courses", {"course_count": count})
    first, _ = poll(client, token, cursor, limit=1)
    assert "reminders" not in first
    clock.current += timedelta(minutes=10)
    resumed, _ = poll(client, token, first["cursor"])
    assert [item["title"] for item in resumed["reminders"]] == ["报告2", "报告3"]
    assert all(item["past_due"] for item in resumed["reminders"])
    assert poll(client, token, resumed["cursor"])[0]["compact"]


def test_reminder_filters_and_source_evidence(workspace, clock):
    client, headers = workspace
    due = clock.current + timedelta(minutes=20)
    publish([
        task(1, due, remote_status="unknown"), task(2, due, retained_after_upstream_drop=True),
        task(3, due, remote_status="submitted"), task(4, due), task(5, due), task(6, due),
        task(7, due), task(8, None), task(9, due - timedelta(days=1)), task(10, due),
    ])
    write_json_file(user_paths.user_dir("alice") / "haoke_state.json", {
        "completed": [4], "hidden": [5],
        "tracking": {
            "6": {"tracking_state": "someday"},
            "7": {"tracking_state": "snoozed", "snooze_until": (due.date() + timedelta(days=1)).isoformat()},
        },
        "overrides": {"10": {"due_ts": (due + timedelta(days=1)).isoformat()}},
    })
    token, cursor = start(client, headers)
    page, text = poll(client, token, cursor)
    assert [r["canonical_ref"] for r in page["reminders"]] == ["haoke:1", "haoke:2"]
    assert all(r["requires_verification"] for r in page["reminders"])
    assert "核对平台" in text


def test_reminders_wait_for_final_event_page_and_reject_stale_cursor(workspace, clock):
    client, headers = workspace
    publish([task(1, clock.current + timedelta(minutes=61))])
    token, cursor = start(client, headers)
    initial, _ = poll(client, token, cursor)
    for count in (1, 2):
        agent_ledger.record_entity_event("alice", "timetable", "updated", "courses", {"course_count": count})
    clock.current += timedelta(minutes=2)
    first, _ = poll(client, token, initial["cursor"], limit=1)
    assert first["has_more"] and "reminders" not in first
    last, _ = poll(client, token, first["cursor"], limit=1)
    assert not last["has_more"] and last["reminders"][0]["canonical_ref"] == "haoke:1"
    for bad in ("wrong:1", cursor + "~bad", cursor + "~99999999999"):
        stale, _ = poll(client, token, bad)
        assert stale["resync_required"] and "reminders" not in stale


def test_personal_deadlines_follow_permissions_and_date_precision(workspace, clock):
    client, headers = workspace
    day = clock.current.date().isoformat()
    client.post("/api/custom/todos", headers=headers, json={"text": "个人报告", "due_date": day})
    recurring_todo_store.create_series("alice", {"title": "每周复习", "first_due_date": day})
    reader, cursor = start(client, headers, reminder_minutes=1440)
    private, text = poll(client, reader, cursor)
    assert "reminders" not in private and "个人报告" not in text
    full = issue(client, headers, name="full", mode="full_collaborate")["token"]
    visible, text = poll(client, full, cursor)
    assert {r["source"] for r in visible["reminders"]} == {"custom", "recurring"}
    assert all(r["deadline"]["date_only"] for r in visible["reminders"])
    assert "个人报告" in text and "每周复习" in text and "23:59:59" not in text


def test_zero_lead_time_and_daytime_quiet_interval(workspace, clock):
    client, headers = workspace
    publish([task(1, clock.current + timedelta(minutes=10))])
    token, cursor = start(client, headers, reminder_minutes=0, quiet_start="12:05", quiet_end="12:20")
    first, _ = poll(client, token, cursor)
    clock.current += timedelta(minutes=10)
    silent, _ = poll(client, token, first["cursor"])
    assert not silent.get("reminders")
    clock.current += timedelta(minutes=10)
    later, _ = poll(client, token, silent["cursor"])
    assert later["reminders"][0]["past_due"]


def test_changing_lead_time_only_surfaces_newly_covered_deadlines(workspace, clock):
    client, headers = workspace
    publish([task(1, clock.current + timedelta(minutes=40)), task(2, clock.current + timedelta(hours=2))])
    token, cursor = start(client, headers)
    first, _ = poll(client, token, cursor)
    assert [r["title"] for r in first["reminders"]] == ["报告1"]
    tool(client, token, "save_preferences", {"reminder_minutes": 180})
    expanded, _ = poll(client, token, first["cursor"])
    assert [r["title"] for r in expanded["reminders"]] == ["报告2"]
    tool(client, token, "save_preferences", {"reminder_minutes": 30})
    narrowed, _ = poll(client, token, expanded["cursor"])
    assert not narrowed.get("reminders")
    clock.current += timedelta(minutes=20)
    later, _ = poll(client, token, narrowed["cursor"])
    assert not later.get("reminders")


def test_earlier_deadline_during_quiet_hours_and_paging(workspace, clock):
    client, headers = workspace
    soon = clock.current + timedelta(minutes=50)
    publish([task(1, soon + timedelta(days=1)), task(2, soon)])
    token, cursor = start(client, headers, quiet_start="12:05", quiet_end="12:30")
    before, _ = poll(client, token, cursor)
    assert [r["title"] for r in before["reminders"]] == ["报告2"]
    clock.current += timedelta(minutes=10)
    publish([task(1, soon), task(2, soon), task(3, soon)])
    night, _ = poll(client, token, before["cursor"], limit=1)
    assert night["events"][0]["type"] == "deadline_changed" and night["has_more"]
    assert "reminders" not in night
    last, _ = poll(client, token, night["cursor"], limit=1)
    assert not last["has_more"] and "reminders" not in last
    clock.current += timedelta(minutes=20)
    wake, _ = poll(client, token, last["cursor"])
    assert [r["title"] for r in wake["reminders"]] == ["报告1", "报告3"]
    assert not poll(client, token, wake["cursor"])[0].get("reminders")


def test_midnight_wake_and_stale_platform_are_not_confirmed(workspace, clock):
    client, headers = workspace
    tomorrow = clock.current.date() + timedelta(days=1)
    midnight = clock.current.replace(hour=0) + timedelta(days=1)
    publish([task(1, midnight), task(2, midnight + timedelta(hours=9))])
    write_json_file(user_paths.user_dir("alice") / "haoke_state.json", {
        "tracking": {"2": {"tracking_state": "snoozed", "snooze_until": tomorrow.isoformat()}},
    })
    token, cursor = start(client, headers, reminder_minutes=1440)
    first, _ = poll(client, token, cursor)
    assert first["reminders"][0]["deadline"]["effective_at"] == (midnight - timedelta(seconds=1)).isoformat()
    platform_sync.mark_disconnected("alice", "haoke", has_cache=True)
    clock.current = midnight + timedelta(hours=8)
    wake, text = poll(client, token, first["cursor"])
    reminder, = wake["reminders"]
    assert reminder["title"] == "报告2" and reminder["requires_verification"]
    assert "核对平台" in text and "haoke" in wake["unconfirmed_sources"]


def test_quiet_poll_skips_unchanged_task_files_but_rechecks_at_deadline(workspace, clock, monkeypatch):
    client, headers = workspace
    publish([task(1, clock.current + timedelta(hours=3))])
    token, cursor = start(client, headers)
    calls = []
    original = agent_v2._platform_tasks

    def count_reads(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_v2, "_platform_tasks", count_reads)
    first, _ = poll(client, token, cursor)
    clock.current += timedelta(minutes=5)
    next_page, _ = poll(client, token, first["cursor"])
    assert next_page["compact"] and len(calls) == 1
    # A replaced cache is noticed even without a new ledger event.
    earlier = clock.current + timedelta(minutes=65)
    write_json_file(user_paths.user_dir("alice") / "haoke_cache.json", [task(1, earlier)])
    changed, _ = poll(client, token, next_page["cursor"])
    assert changed["compact"] and len(calls) == 2
    clock.current += timedelta(minutes=5)
    reached, _ = poll(client, token, changed["cursor"])
    assert reached["reminders"][0]["canonical_ref"] == "haoke:1" and len(calls) == 3


def test_local_reschedules_enter_open_window_but_renaming_does_not_repeat(workspace, clock):
    client, headers = workspace
    today = clock.current.date().isoformat()
    later = (clock.current.date() + timedelta(days=3)).isoformat()
    publish([task(1, clock.current + timedelta(days=3))])
    todo = client.post("/api/custom/todos", headers=headers, json={"text": "自习", "due_date": later}).get_json()["todo"]
    series = recurring_todo_store.create_series("alice", {"title": "复习", "first_due_date": later})
    token, cursor = start(client, headers, mode="full_collaborate", reminder_minutes=1440)
    first, _ = poll(client, token, cursor)
    assert not first.get("reminders")
    endpoint = "/api/actions/" + todo["canonical_ref"]
    assert client.put(endpoint, headers=headers, json={"due_date": today}).status_code == 200
    recurring_todo_store.update_occurrence("alice", series["id"], later, {"due_date": today})
    haoke_client._state_store.update_override("alice", 1, {"due_ts": today})
    updated, _ = poll(client, token, first["cursor"])
    assert {r["source"] for r in updated["reminders"]} == {"haoke", "custom", "recurring"}
    haoke_client._state_store.update_override("alice", 1, {"title": "新标题"})
    assert client.put(endpoint, headers=headers, json={"title": "新标题"}).status_code == 200
    recurring_todo_store.update_occurrence("alice", series["id"], later, {"title": "新标题"})
    changed, _ = poll(client, token, updated["cursor"])
    assert changed["has_changes"] and "reminders" not in changed


def test_returned_report_can_trigger_again_inside_the_same_window(workspace, clock):
    client, headers = workspace
    due = clock.current + timedelta(minutes=30)
    publish([task(1, due)])
    token, cursor = start(client, headers)
    first, _ = poll(client, token, cursor)
    assert first["reminders"][0]["title"] == "报告1"
    publish([task(1, due, remote_status="submitted")])
    submitted, _ = poll(client, token, first["cursor"])
    assert not submitted.get("reminders")
    publish([task(1, due, remote_status="pending")])
    returned, _ = poll(client, token, submitted["cursor"])
    assert returned["reminders"][0]["canonical_ref"] == "haoke:1"
    assert returned["events"][0]["old_remote_status"] == "submitted"
    assert poll(client, token, returned["cursor"])[0]["compact"]


@pytest.mark.parametrize("action", ["create", "complete", "skip", "postpone"])
def test_recurring_deadline_when_an_occurrence_first_surfaces(workspace, clock, action):
    client, headers = workspace
    today = clock.current.date()
    last = (today - timedelta(weeks=1)).isoformat()
    future = (today + timedelta(weeks=1)).isoformat()
    if action != "create":
        series = recurring_todo_store.create_series("alice", {"title": "复习", "first_due_date": last})
    token, cursor = start(client, headers, mode="full_collaborate", reminder_minutes=1440)
    first, _ = poll(client, token, cursor)
    assert "reminders" not in first
    if action == "create":
        series = recurring_todo_store.create_series("alice", {"title": "复习", "first_due_date": today.isoformat()})
    elif action == "complete":
        recurring_todo_store.complete_occurrence("alice", series["id"], last, True)
    elif action == "skip":
        recurring_todo_store.skip_occurrence("alice", series["id"], last)
    else:
        recurring_todo_store.update_occurrence("alice", series["id"], last, {"due_date": future})
    page, _ = poll(client, token, first["cursor"])
    item, = page["reminders"]
    assert item["canonical_ref"] == f"recurring:{series['id']}:{today.isoformat()}"

    # Handling next week early must not cause a second notification for today.
    recurring_todo_store.skip_occurrence("alice", series["id"], future)
    after, _ = poll(client, token, page["cursor"])
    assert after["has_changes"] and "reminders" not in after
