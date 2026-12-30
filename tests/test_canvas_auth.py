from pathlib import Path

import pytest
import requests

import canvas_auth


def _user_dir(root: Path):
    def resolve(username):
        path = root / "users" / username
        path.mkdir(parents=True, exist_ok=True)
        return path

    return resolve


def test_parse_ical_extracts_canvas_id_course_and_cst_due_time():
    raw = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:assignment-uid
SUMMARY:Lab report
DESCRIPTION:Course: Control Systems
URL:https://canvas.example/courses/1/assignments/123#assignment_123
DTSTART:20990710T010000Z
END:VEVENT
END:VCALENDAR
"""

    items = canvas_auth._parse_ical(raw)

    assert len(items) == 1
    assert items[0]["id"] == "canvas:assignment:123"
    assert items[0]["title"] == "Lab report"
    assert items[0]["course"] == "Control Systems"
    assert items[0]["due_str"] == "2099-07-10 09:00"
    assert items[0]["due_ts"] == "2099-07-10T09:00:00+08:00"
    assert items[0]["type_raw"] == "assignment"
    assert items[0]["item_type"] == "assignment"
    assert items[0]["remote_status"] == "unknown"
    assert items[0]["url"] == "https://canvas.example/courses/1/assignments/123#assignment_123"


def test_parse_ical_skips_past_and_missing_due_events():
    raw = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:past
SUMMARY:Past
DTSTART:20000101T000000Z
END:VEVENT
BEGIN:VEVENT
UID:no-due
SUMMARY:No due
END:VEVENT
END:VCALENDAR
"""

    assert canvas_auth._parse_ical(raw) == []


def test_extract_stable_id_hashes_uid_when_url_has_no_canvas_fragment():
    first = canvas_auth._extract_stable_id("https://canvas.example/events/abc", "uid-1")
    second = canvas_auth._extract_stable_id("https://canvas.example/events/abc", "uid-1")
    other = canvas_auth._extract_stable_id("https://canvas.example/events/abc", "uid-2")

    assert first == second
    assert first != other
    assert first.startswith("canvas:event:")


def test_validate_feed_url_rejects_non_https_urls():
    ok, error = canvas_auth.validate_feed_url("http://canvas.example/feed.ics")

    assert ok is False
    assert error == "calendar feed URL must use HTTPS"


def test_save_feed_url_does_not_persist_private_address(tmp_path, monkeypatch):
    user_dir = _user_dir(tmp_path)
    monkeypatch.setattr(canvas_auth, "user_dir", user_dir)

    ok, error = canvas_auth.save_feed_url("alice", "https://127.0.0.1/feed.ics")

    assert ok is False
    assert error == "calendar feed URL must resolve to public addresses"
    assert not (user_dir("alice") / "config.json").exists()


def test_fetch_canvas_planner_writes_cache_on_success(tmp_path, monkeypatch):
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    user_dir = _user_dir(tmp_path)
    monkeypatch.setattr(canvas_auth, "user_dir", user_dir)
    (user_dir("alice") / "config.json").write_text(
        '{"calendar_feed_url": "https://canvas.example/feed.ics"}',
        encoding="utf-8",
    )

    class Response:
        status_code = 200
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:assignment-uid
SUMMARY:Cached item
URL:https://canvas.example/#assignment_456
DTSTART:20990710T010000Z
END:VEVENT
END:VCALENDAR
"""

    monkeypatch.setattr(canvas_auth.requests, "get", lambda url, **kwargs: Response())

    result = canvas_auth.fetch_canvas_planner("alice")

    assert result["ok"] is True
    assert result["cached"] is False
    assert result["data"][0]["id"] == "canvas:assignment:456"
    assert "Cached item" in (user_dir("alice") / "canvas_cache.json").read_text(encoding="utf-8")


def test_fetch_canvas_planner_falls_back_to_cache_on_request_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    user_dir = _user_dir(tmp_path)
    monkeypatch.setattr(canvas_auth, "user_dir", user_dir)
    (user_dir("alice") / "config.json").write_text(
        '{"calendar_feed_url": "https://canvas.example/feed.ics"}',
        encoding="utf-8",
    )
    (user_dir("alice") / "canvas_cache.json").write_text(
        '[{"id": 1, "title": "cached"}]',
        encoding="utf-8",
    )

    def raise_timeout(url, **kwargs):
        raise requests.Timeout("boom")

    monkeypatch.setattr(canvas_auth.requests, "get", raise_timeout)

    result = canvas_auth.fetch_canvas_planner("alice")

    assert result == {"ok": True, "data": [{"id": "canvas:legacy:1", "title": "cached"}], "cached": True}


def test_feed_rejects_untrusted_hosts_and_malformed_urls(monkeypatch):
    monkeypatch.setattr(canvas_auth.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('8.8.8.8', 443))])
    assert canvas_auth.validate_feed_url('https://canvas.tongji.edu.cn/feeds/calendar.ics')[0]
    for url in ('https://attacker.example/feed', 'https://canvas.tongji.edu.cn:444/feed', 'https://[invalid'):
        assert not canvas_auth.validate_feed_url(url)[0]


def test_feed_does_not_follow_redirects_or_log_secret_urls(tmp_path, monkeypatch, caplog):
    resolve = _user_dir(tmp_path)
    monkeypatch.setattr(canvas_auth, 'user_dir', resolve)
    monkeypatch.setattr(canvas_auth, 'validate_feed_url', lambda _: (True, None))
    url = 'https://canvas.tongji.edu.cn/feeds/private-test-secret.ics'
    (resolve('alice') / 'config.json').write_text(__import__('json').dumps({'calendar_feed_url': url}))
    def timeout(target, **kwargs):
        assert kwargs['allow_redirects'] is False
        raise requests.Timeout(target)
    monkeypatch.setattr(canvas_auth.requests, 'get', timeout)
    canvas_auth.fetch_canvas_planner('alice')
    assert 'private-test-secret' not in caplog.text
    assert 'Timeout' in caplog.text


@pytest.mark.parametrize("status_code", [401, 403])
def test_background_refresh_marks_needs_reauth_on_401_and_403(isolated_data, monkeypatch, status_code):
    import auth
    import platform_sync

    auth.register("alice", "password123")
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    ok, _ = canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/expired.ics")
    assert ok is True

    class AuthFailResponse:
        text = "Unauthorized"

    AuthFailResponse.status_code = status_code
    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: AuthFailResponse())

    res = canvas_auth._run_background_refresh("alice")
    assert res["ok"] is False
    assert res["needs_reauth"] is True
    st = platform_sync.get("alice", "canvas")
    assert st["connection_state"] == "needs_reauth"
    assert st["error_code"] == "needs_reauth"


def test_background_refresh_non_auth_http_error_does_not_mark_needs_reauth(isolated_data, monkeypatch):
    import auth
    import platform_sync

    auth.register("alice", "password123")
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    assert canvas_auth.save_feed_url("alice", "https://canvas.tongji.edu.cn/feeds/ok.ics")[0] is True
    platform_sync.mark_connected("alice", "canvas")

    class ServerErrResponse:
        status_code = 502
        text = "Bad Gateway"

    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: ServerErrResponse())
    res = canvas_auth._run_background_refresh("alice")
    assert res["ok"] is False
    assert "needs_reauth" not in res
    st = platform_sync.get("alice", "canvas")
    assert st["connection_state"] == "connected"


def test_fetch_canvas_planner_retains_unfinished_within_30_days_and_excludes_local_done(tmp_path, monkeypatch):
    from datetime import timedelta
    from storage import read_json_file, write_json_file
    from time_semantics import now_shanghai

    ud = _user_dir(tmp_path)
    monkeypatch.setattr(canvas_auth, "user_dir", ud)
    monkeypatch.setattr(canvas_auth, "validate_feed_url", lambda _: (True, None))
    write_json_file(ud("alice") / "config.json", {"calendar_feed_url": "https://canvas.example/feed.ics"})

    now_dt = now_shanghai()
    within_10d = (now_dt - timedelta(days=10)).isoformat()
    expired_45d = (now_dt - timedelta(days=45)).isoformat()
    write_json_file(ud("alice") / "canvas_cache.json", [
        {"id": "canvas:assignment:keep", "title": "未完成留存", "due_ts": within_10d, "item_type": "assignment", "remote_status": "unknown"},
        {"id": "canvas:assignment:done", "title": "本地已完成", "due_ts": within_10d, "item_type": "assignment", "remote_status": "unknown"},
        {"id": "canvas:assignment:hidden", "title": "本地已忽略", "due_ts": within_10d, "item_type": "assignment", "remote_status": "unknown"},
        {"id": "canvas:assignment:old", "title": "超30天", "due_ts": expired_45d, "item_type": "assignment", "remote_status": "unknown"},
    ])
    canvas_auth.save_state("alice", {
        "completed": ["canvas:assignment:done"],
        "hidden": ["canvas:assignment:hidden"],
        "deleted": [],
        "highlighted": [],
        "overrides": {},
    })

    class Response:
        status_code = 200
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:fresh-uid
SUMMARY:Fresh Canvas Task
URL:https://canvas.example/#assignment_999
DTSTART:20990710T010000Z
END:VEVENT
END:VCALENDAR
"""

    monkeypatch.setattr(canvas_auth.requests, "get", lambda *a, **kw: Response())
    res = canvas_auth.fetch_canvas_planner("alice")
    assert res["ok"] is True
    by_id = {it["id"]: it for it in read_json_file(ud("alice") / "canvas_cache.json", [])}
    assert set(by_id) == {"canvas:assignment:keep", "canvas:assignment:999"}
    assert by_id["canvas:assignment:keep"]["retained_after_upstream_drop"] is True
    assert by_id["canvas:assignment:999"]["item_type"] == "assignment"
    assert by_id["canvas:assignment:999"]["remote_status"] == "unknown"
