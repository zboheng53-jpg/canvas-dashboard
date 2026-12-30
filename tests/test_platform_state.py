from datetime import datetime, timedelta, timezone

from platform_state import (
    PlatformStateStore,
    build_platform_todos_response,
    normalize_state,
)


CST = timezone(timedelta(hours=8))


def test_state_store_preserves_int_ids(tmp_path):
    store = PlatformStateStore(lambda username: tmp_path / username / "canvas_state.json", int)

    state = store.update("alice", "hide", "42")
    assert state["hidden"] == [42]

    state = store.update("alice", "highlight", 42)
    assert state["highlighted"] == [42]

    state = store.update("alice", "delete", "42")
    assert state["hidden"] == []
    assert state["highlighted"] == []
    assert state["deleted"] == [42]


def test_state_store_preserves_string_ids(tmp_path):
    store = PlatformStateStore(lambda username: tmp_path / username / "zhihuishu_state.json", str)

    state = store.update("alice", "hide", 42)
    assert state["hidden"] == ["42"]

    state = store.update("alice", "delete", 42)
    assert state["hidden"] == []
    assert state["deleted"] == ["42"]


def test_normalize_state_adds_missing_keys_and_casts_ids():
    state = normalize_state({"hidden": ["1"], "highlighted": [2]}, int)

    assert state == {"hidden": [1], "highlighted": [2], "deleted": [], "completed": [], "overrides": {}}


def test_build_platform_todos_response_filters_deleted_and_adds_state():
    state = {"hidden": [1], "highlighted": [2], "deleted": [3]}
    result = {
        "ok": True,
        "data": [
            {"id": 1, "title": "hidden"},
            {"id": 2, "title": "highlighted"},
            {"id": 3, "title": "deleted"},
        ],
        "cached": False,
    }

    response = build_platform_todos_response(result, state)

    assert [item["id"] for item in response["data"]] == [1, 2]
    assert response["hidden"] == [1]
    assert response["highlighted"] == [2]
    assert response["deleted"] == [3]
    assert response["cached"] is False


def test_build_platform_todos_response_supports_items_key():
    state = {"hidden": ["zxm_1"], "highlighted": [], "deleted": []}
    result = {"ok": True, "items": [{"id": "zxm_1"}, {"id": "zxm_2"}], "cached": True}

    response = build_platform_todos_response(result, state, items_key="items")

    assert response["items"] == result["items"]
    assert response["data"] == result["items"]
    assert response["cached"] is True


def test_build_platform_todos_response_auto_deletes_expired_hidden_item():
    now = datetime(2026, 7, 9, 12, 0, tzinfo=CST)
    state = {"hidden": [1], "highlighted": [], "deleted": []}
    saved = []
    result = {
        "ok": True,
        "data": [
            {"id": 1, "due_ts": (now - timedelta(hours=1)).isoformat()},
            {"id": 2, "due_ts": (now + timedelta(hours=1)).isoformat()},
        ],
    }

    response = build_platform_todos_response(
        result,
        state,
        save_state=lambda changed_state: saved.append(changed_state.copy()),
        now=now,
        auto_delete_expired_hidden=True,
    )

    item = response["data"][0]
    assert [row["id"] for row in response["data"]] == [2]
    assert item["due_ts"] == (now + timedelta(hours=1)).isoformat()
    assert item["due_str"] == "2026-07-09 13:00"
    assert item["deadline"] == {"day": "2026-07-09", "effective_at": item["due_ts"], "date_only": False}
    assert response["hidden"] == []
    assert response["deleted"] == [1]
    assert saved == [{"hidden": [], "highlighted": [], "deleted": [1], "completed": [], "overrides": {}}]


def test_platform_local_completion_and_overrides_survive_source_refresh(tmp_path):
    store = PlatformStateStore(lambda username: tmp_path / username / "state.json", str)
    store.update("alice", "complete", "task-1")
    state = store.update_override("alice", "task-1", {"title": "本地标题", "due_ts": "2026-07-12T09:00:00+08:00"})

    response = build_platform_todos_response(
        {"ok": True, "data": [{"id": "task-1", "title": "平台标题", "due_ts": "2026-07-11T09:00:00+08:00", "course": "不可修改"}]},
        state,
    )

    item = response["data"][0]
    assert item["done"] is True
    assert item["title"] == "本地标题"
    assert item["platform_title"] == "平台标题"
    assert item["due_str"] == "2026-07-12 09:00"
    assert item["course"] == "不可修改"


def test_cached_dates_are_normalized_without_mutating_upstream():
    raw = {"ok": True, "data": [{"id": 1, "due_str": "12-31 16:30", "due_ts": "2026-12-31T16:30:00Z"}]}
    response = build_platform_todos_response(raw, {})
    assert response['data'][0]['due_str'] == '2027-01-01 00:30'
    assert raw['data'][0]['due_str'] == '12-31 16:30'
    cleared = build_platform_todos_response(raw, {'overrides': {'1': {'due_ts': None}}})
    assert cleared['data'][0]['due_str'] == '—'


def test_platform_state_tracking_snooze_someday_review_and_actor(isolated_data):
    import agent_ledger
    import user_paths

    store = PlatformStateStore(lambda u: user_paths.user_dir(u) / "canvas_state.json", str, cache_filename="canvas_cache.json")

    # Snoozed requires valid YYYY-MM-DD
    try:
        store.set_tracking("alice", "canvas:1", tracking_state="snoozed")
        assert False, "Expected ValueError"
    except ValueError:
        pass

    state = store.set_tracking("alice", "canvas:1", tracking_state="snoozed", snooze_until="2026-07-15", review=True, actor="agent:tok_1")
    entry = state["tracking"]["canvas:1"]
    assert entry["tracking_state"] == "snoozed"
    assert entry["snooze_until"] == "2026-07-15"
    assert entry["last_reviewed_at"] is not None

    # Save preserves tracking
    saved = store.save("alice", {"hidden": [], "highlighted": [], "deleted": [], "completed": [], "overrides": {}})
    assert saved["tracking"]["canvas:1"]["tracking_state"] == "snoozed"

    # Someday clears snooze_until
    state2 = store.set_tracking("alice", "canvas:1", tracking_state="someday", actor="web")
    assert state2["tracking"]["canvas:1"]["tracking_state"] == "someday"
    assert state2["tracking"]["canvas:1"]["snooze_until"] is None
    assert state2["tracking"]["canvas:1"]["last_reviewed_at"] is not None

    # build_platform_todos_response projects tracking fields when present
    resp = build_platform_todos_response({"ok": True, "data": [{"id": "canvas:1", "title": "HW"}]}, state2)
    assert resp["data"][0]["tracking_state"] == "someday"
    assert resp["data"][0]["last_reviewed_at"] is not None

    # Update passes actor through to agent_ledger
    store.update("alice", "complete", "canvas:1", note="done", actor="agent:tok_1")
    events = agent_ledger.changes("alice", "initial:0")["events"]
    assert any(e["type"] == "platform_assignment_tracking_updated" and e["actor"] == "agent:tok_1" for e in events)
    assert any(e["type"] == "assignment_completed" and e["actor"] == "agent:tok_1" for e in events)


def test_platform_state_completed_retention_and_archive(tmp_path):
    store = PlatformStateStore(lambda username: tmp_path / username / "canvas_state.json", int)
    now = datetime(2026, 7, 20, 12, 0, tzinfo=CST)
    old_ts = (now - timedelta(days=10)).isoformat()
    recent_ts = (now - timedelta(days=2)).isoformat()

    state = {
        "hidden": [],
        "highlighted": [],
        "deleted": [],
        "completed": [1, 2],
        "overrides": {},
        "completed_at": {"1": old_ts, "2": recent_ts},
    }
    store.save("alice", state)
    loaded = store.load("alice")
    raw_items = [
        {"id": 1, "title": "Old HW", "due_ts": old_ts},
        {"id": 2, "title": "Recent HW", "due_ts": recent_ts},
        {"id": 3, "title": "Pending HW", "due_ts": (now + timedelta(days=2)).isoformat()},
    ]

    # 7-day retention hides item 1 from homepage response while preserving state["completed"]
    resp7 = build_platform_todos_response({"ok": True, "data": raw_items}, loaded, now=now, completed_retention_days=7)
    assert [item["id"] for item in resp7["data"]] == [2, 3]
    assert resp7["completed"] == [1, 2]

    # Disabling retention (0) shows item 1 again
    resp0 = build_platform_todos_response({"ok": True, "data": raw_items}, loaded, now=now, completed_retention_days=0)
    assert [item["id"] for item in resp0["data"]] == [1, 2, 3]

    # Manual archive hides all completed items without removing them from completed
    archived_count = store.archive_completed("alice")
    assert archived_count == 2
    after_archive = store.load("alice")
    assert after_archive["completed"] == [1, 2]
    assert set(after_archive["completed_archived"]) == {1, 2}

    resp_archived = build_platform_todos_response({"ok": True, "data": raw_items}, after_archive, now=now, completed_retention_days=0)
    assert [item["id"] for item in resp_archived["data"]] == [3]

    # Reopening and re-completing item 2 clears its archived flag
    store.update("alice", "uncomplete", 2)
    store.update("alice", "complete", 2)
    after_recomplete = store.load("alice")
    assert after_recomplete["completed_archived"] == [1]
    resp_recompleted = build_platform_todos_response({"ok": True, "data": raw_items}, after_recomplete, now=now, completed_retention_days=7)
    assert [item["id"] for item in resp_recompleted["data"]] == [2, 3]
