from services import workspace as workspace_service
import web_common
import json

import pytest
from icalendar import Calendar

import app as dashboard_app
import apple_calendar
import canvas_auth
import haoke_client
import http_sync
import project_store
import schedule_store
import user_paths
import zhihuishu_store
import zhixuemeng_client


@pytest.fixture
def calendar_client(tmp_path, monkeypatch):
    def resolve_user_dir(username):
        path = tmp_path / "users" / username
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(user_paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app, "user_dir", resolve_user_dir)
    monkeypatch.setattr(workspace_service, "user_dir", resolve_user_dir)
    monkeypatch.setattr(apple_calendar, "DATA_DIR", tmp_path)
    monkeypatch.setattr(apple_calendar, "user_dir", resolve_user_dir)
    monkeypatch.setattr(zhihuishu_store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app.settings, "APPLE_CALENDAR_ENABLED", True)
    dashboard_app.app.config.update(TESTING=True)
    with dashboard_app.app.test_client() as client:
        with client.session_transaction() as sess:
            sess["username"] = "alice"
            sess["_csrf_token"] = "csrf-test-token"
        client.csrf_headers = {"X-CSRF-Token": "csrf-test-token"}
        yield client, resolve_user_dir


def test_calendar_subscription_reads_only_active_cached_tasks(calendar_client, monkeypatch):
    client, user_dir = calendar_client
    user_dir("alice").joinpath("custom_todos.json").write_text(
        json.dumps([
            {
                "id": 1,
                "text": "Custom due date",
                "due_date": "2099-07-11",
                "done": False,
                "subtasks": [
                    {"id": 1, "text": "Active subtask", "due_date": "2099-07-13", "done": False},
                    {"id": 2, "text": "Completed subtask", "due_date": "2099-07-13", "done": True},
                    {"id": 3, "text": "Undated subtask", "done": False},
                ],
            },
            {"id": 2, "text": "Completed custom", "due_date": "2099-07-11", "done": True},
            {
                "id": 3,
                "text": "Undated parent",
                "due_date": None,
                "done": False,
                "subtasks": [
                    {"id": 1, "text": "Subtask without parent date", "due_date": "2099-07-14", "done": False},
                ],
            },
            {
                "id": 4,
                "text": "Completed parent",
                "due_date": None,
                "done": True,
                "subtasks": [
                    {"id": 1, "text": "Subtask of completed parent", "due_date": "2099-07-15", "done": False},
                ],
            },
        ]),
        encoding="utf-8",
    )
    user_dir("alice").joinpath("canvas_cache.json").write_text(
        json.dumps([
            {"id": 11, "title": "Canvas visible", "due_ts": "2099-07-12T09:00:00+08:00"},
            {"id": 12, "title": "Canvas hidden", "due_ts": "2099-07-12T09:00:00+08:00"},
        ]),
        encoding="utf-8",
    )
    user_dir("alice").joinpath("canvas_state.json").write_text('{"hidden": [12], "highlighted": [], "deleted": []}', encoding="utf-8")
    user_dir("alice").joinpath("haoke_cache.json").write_text(
        json.dumps([{"id": 21, "title": "Haoke visible", "due_ts": "2099-07-12T10:00:00+08:00"}]),
        encoding="utf-8",
    )
    user_dir("alice").joinpath("zhixuemeng_cache.json").write_text(
        json.dumps({"items": [{"id": "zxm-31", "title": "Zxm visible", "due_ts": "2099-07-12T11:00:00+08:00"}]}),
        encoding="utf-8",
    )
    zhihuishu_store.save_cache("alice", [{"id": "zhs-41", "title": "Zhs visible", "due_ts": "2099-07-12T12:00:00+08:00"}])
    for source, item_id, title in (
        ("ketangpai", "ktp_hw_51", "Ketangpai visible"),
        ("tongjioj", "tjoj_61", "Tongji OJ visible"),
    ):
        user_dir("alice").joinpath(f"{source}_cache.json").write_text(
            json.dumps({"items": [{
                "id": item_id,
                "title": title,
                "due_ts": "2099-07-12T23:59:00+08:00",
            }]}),
            encoding="utf-8",
        )
    project = project_store.create_project(
        "alice",
        {"name": "Python 学习", "due_date": "2099-09-01"},
    )
    project_task = project_store.create_task(
        "alice",
        project["id"],
        {"name": "NumPy 数组练习", "due_date": "2099-08-02"},
    )

    monkeypatch.setattr(http_sync, "submit_http_sync", lambda *args, **kwargs: pytest.fail("calendar subscription must not queue a refresh"))
    monkeypatch.setattr(canvas_auth, "fetch_canvas_planner", lambda *args, **kwargs: pytest.fail("calendar subscription must not fetch Canvas"))
    monkeypatch.setattr(haoke_client, "fetch_haoke_todos", lambda *args, **kwargs: pytest.fail("calendar subscription must not fetch 好课"))
    monkeypatch.setattr(zhixuemeng_client, "fetch_assignments", lambda *args, **kwargs: pytest.fail("calendar subscription must not fetch 智学盟"))

    created = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers)

    assert created.status_code == 200
    path = created.get_json()["path"]

    with dashboard_app.app.test_client() as anonymous_client:
        response = anonymous_client.get(path)

    assert response.status_code == 200
    assert response.content_type == "text/calendar; charset=utf-8"
    body = response.get_data(as_text=True)
    for title in (
        "Custom due date",
        "Active subtask",
        "Subtask without parent date",
        "Canvas visible",
        "Haoke visible",
        "Zxm visible",
        "Zhs visible",
        "Ketangpai visible",
        "Tongji OJ visible",
        "NumPy 数组练习 · Python 学习",
        "项目截止 · Python 学习",
    ):
        assert title in body
    assert "DTSTART;VALUE=DATE:20990711" in body
    assert "DTSTART;VALUE=DATE:20990713" in body
    assert "DTSTART;VALUE=DATE:20990714" in body
    assert "UID:custom-1-subtask-1@canvas-dashboard" in body
    assert "UID:custom-3-subtask-1@canvas-dashboard" in body
    assert f"UID:project-task-{project['id']}-{project_task['id']}@canvas-dashboard" in body
    assert f"UID:project-due-{project['id']}@canvas-dashboard" in body
    assert "Completed custom" not in body
    assert "Completed subtask" not in body
    assert "Undated subtask" not in body
    assert "Subtask of completed parent" not in body
    assert "Canvas hidden" not in body
    assert "alice" not in body


def test_calendar_subscription_token_is_revocable(calendar_client):
    client, _ = calendar_client

    created = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers)
    assert created.status_code == 200
    path = created.get_json()["path"]

    revoked = client.delete("/api/apple-calendar/subscription", headers=client.csrf_headers)
    assert revoked.status_code == 200
    assert revoked.get_json() == {"ok": True}

    with dashboard_app.app.test_client() as anonymous_client:
        assert anonymous_client.get(path).status_code == 404
        assert anonymous_client.get("/calendar/not-a-token.ics").status_code == 404


@pytest.mark.parametrize("source,item_id", [("ketangpai", "ktp_hw_1"), ("tongjioj", "tjoj_1")])
@pytest.mark.parametrize("suffix", [".ics", "/assignments.ics", ".ics?category=assignments"])
def test_existing_calendar_link_reflects_cached_updates_and_local_state(
    calendar_client, monkeypatch, source, item_id, suffix,
):
    client, user_dir = calendar_client
    cache_path = user_dir("alice") / f"{source}_cache.json"
    state_path = user_dir("alice") / f"{source}_state.json"
    original = {"id": item_id, "title": "原作业", "due_ts": "2099-07-12T23:59:00+08:00"}
    cache_path.write_text(json.dumps({"items": [original]}), encoding="utf-8")
    user_dir("bob").joinpath(f"{source}_cache.json").write_text(
        json.dumps({"items": [{**original, "title": "另一个账户的作业"}]}), encoding="utf-8",
    )
    token = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers).get_json()["token"]
    path = f"/calendar/{token}{suffix}"
    monkeypatch.setattr("requests.sessions.Session.request", lambda *args, **kwargs: pytest.fail("subscription must not fetch upstream"))

    def events():
        with dashboard_app.app.test_client() as anonymous:
            response = anonymous.get(path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
        return {str(event["UID"]): event for event in Calendar.from_ical(response.data).walk("VEVENT")}

    uid = f"{source}-{item_id}@canvas-dashboard"
    assert str(events()[uid]["SUMMARY"]) == "原作业"
    cache_path.write_text(json.dumps({"items": [original, {
        "id": "new", "title": "新同步的作业", "due_ts": "2099-07-13T23:59:00+08:00",
    }]}), encoding="utf-8")
    state_path.write_text(json.dumps({"overrides": {item_id: {
        "title": "本地改名", "due_ts": "2099-07-14T23:59:00+08:00",
    }}}), encoding="utf-8")
    updated = events()
    assert set(updated) == {uid, f"{source}-new@canvas-dashboard"}
    assert str(updated[uid]["SUMMARY"]) == "本地改名"
    assert updated[uid].decoded("DTSTART").isoformat() == "2099-07-14T23:58:00+08:00"
    assert updated[uid].decoded("DTEND").isoformat() == "2099-07-14T23:59:00+08:00"
    alarm, = updated[uid].walk("VALARM")
    assert alarm.decoded("TRIGGER").isoformat() == "2099-07-14T14:59:00+00:00"
    assert str(updated[f"{source}-new@canvas-dashboard"]["SUMMARY"]) == "新同步的作业"

    state_path.write_text(json.dumps({"completed": [item_id], "deleted": ["new"]}), encoding="utf-8")
    assert events() == {}


def test_project_calendar_events_keep_uids_through_renames_and_follow_status(calendar_client):
    client, _ = calendar_client
    project = project_store.create_project(
        "alice",
        {"name": "Python 学习", "due_date": "2099-09-01"},
    )
    task = project_store.create_task(
        "alice",
        project["id"],
        {"name": "NumPy 练习", "due_date": "2099-08-02"},
    )
    bob = project_store.create_project(
        "bob",
        {"name": "Bob 私有项目", "due_date": "2099-09-03"},
    )
    project_store.create_task(
        "bob",
        bob["id"],
        {"name": "Bob 私有任务", "due_date": "2099-08-04"},
    )
    path = client.post(
        "/api/apple-calendar/subscription",
        headers=client.csrf_headers,
    ).get_json()["path"]

    with dashboard_app.app.test_client() as anonymous:
        before = anonymous.get(path).get_data(as_text=True)

    task_uid = f"UID:project-task-{project['id']}-{task['id']}@canvas-dashboard"
    due_uid = f"UID:project-due-{project['id']}@canvas-dashboard"
    assert before.count(task_uid) == 1
    assert before.count(due_uid) == 1
    assert "Bob 私有项目" not in before
    assert "Bob 私有任务" not in before

    client.put(
        f"/api/projects/{project['id']}",
        json={"name": "Python 数据处理", "due_date": "2099-09-05"},
        headers=client.csrf_headers,
    )
    client.put(
        f"/api/projects/{project['id']}/tasks/{task['id']}",
        json={"name": "数组练习", "due_date": "2099-08-06"},
        headers=client.csrf_headers,
    )
    with dashboard_app.app.test_client() as anonymous:
        renamed = anonymous.get(path).get_data(as_text=True)
    assert renamed.count(task_uid) == 1
    assert renamed.count(due_uid) == 1
    assert "SUMMARY:数组练习 · Python 数据处理" in renamed
    assert "DTSTART;VALUE=DATE:20990806" in renamed
    assert "NumPy 练习" not in renamed

    client.post(
        f"/api/projects/{project['id']}/archive",
        headers=client.csrf_headers,
    )
    with dashboard_app.app.test_client() as anonymous:
        archived = anonymous.get(path).get_data(as_text=True)
    assert task_uid not in archived
    assert due_uid not in archived

    client.post(
        f"/api/projects/{project['id']}/reopen",
        headers=client.csrf_headers,
    )
    with dashboard_app.app.test_client() as anonymous:
        reopened = anonymous.get(path).get_data(as_text=True)
    assert reopened.count(task_uid) == 1
    assert reopened.count(due_uid) == 1


def test_calendar_subscription_is_unavailable_until_https_activation(calendar_client, monkeypatch):
    client, _ = calendar_client
    monkeypatch.setattr(dashboard_app.settings, "APPLE_CALENDAR_ENABLED", False)

    created = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers)

    assert created.status_code == 404
    with dashboard_app.app.test_client() as anonymous_client:
        assert anonymous_client.get("/calendar/not-a-token.ics").status_code == 404


def test_calendar_subscription_includes_courses_and_schedule_items(calendar_client):
    client, user_dir = calendar_client
    schedule_store.save_courses(
        "alice",
        term="2026-2027学年 第一学期",
        semester_start="2026-09-07",
        courses=[
            {
                "name": "概率论与数理统计",
                "code": "MATH101",
                "teacher": "张老师",
                "location": "四平路校区 · 北101",
                "sessions": [
                    {
                        "weekday": 0,
                        "start_time": "08:00",
                        "end_time": "09:35",
                        "location": "四平路校区 · 北101",
                        "weeks": [1, 2],
                    }
                ],
            }
        ],
        updated_at="2026-09-08T10:00:00+08:00",
    )
    schedule_store.create_item("alice", "one_off", {
        "title": "晚间复盘",
        "date": "2026-09-14",
        "start_time": "19:00",
        "end_time": "19:30",
        "location": "自习室",
    })

    created = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers)
    assert created.status_code == 200
    path = created.get_json()["path"]

    with dashboard_app.app.test_client() as anonymous_client:
        response = anonymous_client.get(path)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "SUMMARY:概率论与数理统计" in body
    assert "LOCATION:四平路校区 · 北101" in body
    assert "DTSTART;TZID=Asia/Shanghai:20260907T080000" in body
    assert "DTEND;TZID=Asia/Shanghai:20260907T093500" in body
    assert "DTSTART;TZID=Asia/Shanghai:20260914T080000" in body
    assert "DTEND;TZID=Asia/Shanghai:20260914T093500" in body
    assert "SUMMARY:晚间复盘" in body
    assert "LOCATION:自习室" in body
    assert "DTSTART;TZID=Asia/Shanghai:20260914T190000" in body


def test_calendar_subscription_includes_recent_assignments_and_midnight(calendar_client):
    client, user_dir = calendar_client
    now = dashboard_app.datetime.now(web_common.CST)
    today_iso = now.date().isoformat()
    user_dir("alice").joinpath("canvas_cache.json").write_text(
        json.dumps([
            {"id": 101, "title": "今日零点截止作业", "due_ts": f"{today_iso}T00:00:00+08:00", "course": "自动控制"},
            {"id": 102, "title": "两周前逾期作业", "due_ts": f"{(now - dashboard_app.timedelta(days=14)).isoformat()}", "course": "计算机网络"},
            {"id": 103, "title": "两月前逾期过久作业", "due_ts": f"{(now - dashboard_app.timedelta(days=60)).isoformat()}", "course": "过旧课程"},
        ]),
        encoding="utf-8",
    )
    user_dir("alice").joinpath("canvas_state.json").write_text('{"hidden": [], "highlighted": [], "deleted": []}', encoding="utf-8")

    created = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers)
    assert created.status_code == 200
    path = created.get_json()["path"]

    with dashboard_app.app.test_client() as anonymous_client:
        response = anonymous_client.get(path)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "今日零点截止作业" in body
    assert "两周前逾期作业" in body
    assert "两月前逾期过久作业" not in body
    midnight_event = next(
        event for event in Calendar.from_ical(body).walk("VEVENT")
        if str(event["SUMMARY"]) == "今日零点截止作业"
    )
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    assert midnight_event.decoded("DTSTART") == midnight - dashboard_app.timedelta(minutes=1)
    assert midnight_event.decoded("DTEND") == midnight
    alarm, = midnight_event.walk("VALARM")
    assert alarm.decoded("TRIGGER") == midnight - dashboard_app.timedelta(hours=1)


def test_calendar_category_subscriptions_isolation(calendar_client):
    client, user_dir = calendar_client
    # 1. Add course
    schedule_store.save_courses(
        "alice",
        term="2026-2027学年 第一学期",
        semester_start="2026-09-07",
        courses=[
            {
                "name": "高等数学",
                "code": "MATH001",
                "sessions": [
                    {"weekday": 0, "start_time": "10:00", "end_time": "11:35", "weeks": [1]}
                ],
            }
        ],
        updated_at="2026-09-08T10:00:00+08:00",
    )
    # 2. Add assignment
    user_dir("alice").joinpath("custom_todos.json").write_text(
        json.dumps([{"id": 1, "text": "高数作业第一章", "due_date": "2026-09-14", "done": False}]),
        encoding="utf-8",
    )
    # 3. Add project
    project = project_store.create_project("alice", {"name": "考研复习"})
    project_store.create_task("alice", project["id"], {"name": "背单词50个", "due_date": "2026-09-14"})
    # 4. Add schedule item
    schedule_store.create_item("alice", "one_off", {
        "title": "图书馆打卡",
        "date": "2026-09-14",
        "start_time": "14:00",
        "end_time": "16:00",
    })

    created = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers)
    assert created.status_code == 200
    res_data = created.get_json()
    assert res_data["ok"] is True
    feeds = {f["id"]: f for f in res_data["feeds"]}
    assert set(feeds.keys()) == {"courses", "assignments", "projects", "schedule", "all"}
    token = res_data["token"]

    with dashboard_app.app.test_client() as anonymous_client:
        # Courses only
        res = anonymous_client.get(f"/calendar/{token}/courses.ics")
        assert res.status_code == 200
        body = res.get_data(as_text=True)
        assert "高等数学" in body
        assert "X-WR-CALNAME:Canvas Dashboard · 课表" in body
        assert "X-APPLE-CALENDAR-COLOR:#2563EB" in body
        assert "高数作业第一章" not in body
        assert "背单词50个" not in body
        assert "图书馆打卡" not in body

        # Query param ?category=courses should match
        res_qp = anonymous_client.get(f"/calendar/{token}.ics?category=courses")
        assert res_qp.status_code == 200
        assert "高等数学" in res_qp.get_data(as_text=True)
        assert "高数作业第一章" not in res_qp.get_data(as_text=True)

        # Assignments only
        res = anonymous_client.get(f"/calendar/{token}/assignments.ics")
        assert res.status_code == 200
        body = res.get_data(as_text=True)
        assert "高数作业第一章" in body
        assert "X-WR-CALNAME:Canvas Dashboard · 作业" in body
        assert "X-APPLE-CALENDAR-COLOR:#DC2626" in body
        assert "高等数学" not in body
        assert "背单词50个" not in body
        assert "图书馆打卡" not in body

        # Projects only
        res = anonymous_client.get(f"/calendar/{token}/projects.ics")
        assert res.status_code == 200
        body = res.get_data(as_text=True)
        assert "背单词50个" in body
        assert "X-WR-CALNAME:Canvas Dashboard · 计划" in body
        assert "X-APPLE-CALENDAR-COLOR:#EA580C" in body
        assert "高等数学" not in body
        assert "高数作业第一章" not in body
        assert "图书馆打卡" not in body

        # Schedule only
        res = anonymous_client.get(f"/calendar/{token}/schedule.ics")
        assert res.status_code == 200
        body = res.get_data(as_text=True)
        assert "图书馆打卡" in body
        assert "X-WR-CALNAME:Canvas Dashboard · 日程" in body
        assert "X-APPLE-CALENDAR-COLOR:#059669" in body
        assert "高等数学" not in body
        assert "高数作业第一章" not in body
        assert "背单词50个" not in body

        # All-in-one
        res = anonymous_client.get(f"/calendar/{token}.ics")
        assert res.status_code == 200
        body = res.get_data(as_text=True)
        assert "高等数学" in body
        assert "高数作业第一章" in body
        assert "背单词50个" in body
        assert "图书馆打卡" in body

        # Invalid category
        assert anonymous_client.get(f"/calendar/{token}/nonexistent.ics").status_code == 404
        assert anonymous_client.get(f"/calendar/{token}.ics?category=nonexistent").status_code == 404

        # Invalid token
        assert anonymous_client.get("/calendar/wrong-token/courses.ics").status_code == 404


def test_calendar_subscription_get_status_lifecycle(calendar_client, monkeypatch):
    client, _ = calendar_client

    with dashboard_app.app.test_client() as anonymous:
        assert anonymous.get("/api/apple-calendar/subscription").status_code == 401

    initial = client.get("/api/apple-calendar/subscription")
    assert initial.status_code == 200
    initial_data = initial.get_json()
    assert {k: initial_data[k] for k in ("ok", "active", "created_at")} == {
        "ok": True,
        "active": False,
        "created_at": None,
    }
    assert isinstance(initial_data.get("sync_credibility"), dict)

    created = client.post("/api/apple-calendar/subscription", headers=client.csrf_headers)
    assert created.status_code == 200
    plaintext_token = created.get_json()["token"]

    active = client.get("/api/apple-calendar/subscription")
    assert active.status_code == 200
    active_data = active.get_json()
    assert active_data["ok"] is True
    assert active_data["active"] is True
    assert isinstance(active_data["created_at"], str) and "+08:00" in active_data["created_at"]
    assert "token" not in active_data
    assert "token_hash" not in active_data
    assert plaintext_token not in active.get_data(as_text=True)

    revoked = client.delete("/api/apple-calendar/subscription", headers=client.csrf_headers)
    assert revoked.status_code == 200 and revoked.get_json() == {"ok": True}

    after_revoke = client.get("/api/apple-calendar/subscription")
    assert after_revoke.status_code == 200
    after_revoke_data = after_revoke.get_json()
    assert {k: after_revoke_data[k] for k in ("ok", "active", "created_at")} == {
        "ok": True,
        "active": False,
        "created_at": None,
    }
    assert isinstance(after_revoke_data.get("sync_credibility"), dict)

    monkeypatch.setattr(dashboard_app.settings, "APPLE_CALENDAR_ENABLED", False)
    assert client.get("/api/apple-calendar/subscription").status_code == 404


