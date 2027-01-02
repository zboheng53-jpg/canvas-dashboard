"""Exercise the same platform writeback and per-account read progress used by the overview."""
import agent_ledger
import app as dashboard
import auth
import platform_sync
import sync_credibility
from storage import read_json_file, write_json_file
from user_paths import user_dir


API = "/api/dashboard/academic-changes"
CSRF = {"X-CSRF-Token": "dashboard-test"}


def client_for(name):
    assert auth.register(name, "test-password-123")[0]
    client = dashboard.app.test_client()
    account_id, version = auth.session_identity(name)
    with client.session_transaction() as session:
        session.update(username=name, account_id=account_id, session_version=version,
                       _csrf_token=CSRF["X-CSRF-Token"])
    return client


def publish(name, *rows):
    seq, started = platform_sync.begin_sync_attempt()
    path = user_dir(name) / "haoke_cache.json"
    result = platform_sync.commit_sync_writeback(
        name, "haoke", attempt_seq=seq, attempt_started_at=started,
        outcome=sync_credibility.SyncOutcome("haoke", "complete_success", has_cache=True),
        write_cache_fn=lambda: write_json_file(path, list(rows)),
    )
    assert result["committed"] and result["cache_written"]


def task(key, due=None, **fields):
    return dict(id=key, title=f"实验报告 {key}", course="电路", due_ts=due, **fields)


def test_overview_baseline_and_net_changes(isolated_data, monkeypatch):
    client = client_for("alice")
    monkeypatch.setattr(dashboard, "_weather_cache", {"siping": {"data": {"ok": True}, "cached_at": 1e11}})
    publish("alice", task(1, "2026-07-16"))
    publish("alice", task(1, "2026-07-14"), task(2), task(3, "2026-07-20"))
    initial = client.get("/api/bootstrap?view=overview")
    assert initial.get_json()["academic_changes"]["items"] == []
    assert client.get("/api/bootstrap?view=overview", headers={"If-None-Match": initial.headers["ETag"]}).status_code == 304

    publish("alice", task(1, "2026-07-12"), task(2, description="调整"), task(3, "2026-07-21"), task(4))
    publish("alice", task(1, "2026-07-10T16:00:00Z"), task(2, description="修订"),
            task(3, "2026-07-20"), task(4, "2026-07-17"))
    summary = client.get("/api/bootstrap?view=overview").get_json()["academic_changes"]
    assert summary == client.get(API).get_json()["academic_changes"]
    assert [(r["ref"], r["kind"]) for r in summary["items"]] == [
        ("haoke:1", "earlier"), ("haoke:4", "added"), ("haoke:2", "updated"),
    ]
    assert summary["items"][0]["before"] == "2026-07-14"
    assert summary["items"][0]["after"] == "2026-07-10 23:59"
    assert "description" not in str(summary)


def test_acknowledge_only_displayed_batch_and_keep_agent_independent(isolated_data):
    alice, bob = client_for("alice"), client_for("bobby")
    for client, name in ((alice, "alice"), (bob, "bobby")):
        client.get(API)
        publish(name, task(1))
        publish(name, task(1), task(2))
    first = alice.get(API).get_json()["academic_changes"]
    agent_before = agent_ledger.changes("alice")["cursor"]
    publish("alice", task(1), task(2), task(3))
    receipt = {"cursor": first["cursor"], "refs": ["haoke:2"]}
    assert alice.post(API, json=receipt).status_code == 403
    assert bob.post(API, json=receipt, headers=CSRF).status_code == 409
    assert alice.post(API, json={"cursor": "bad"}, headers=CSRF).status_code == 400
    reply = alice.post(API, json=receipt, headers=CSRF).get_json()
    remaining = reply["academic_changes"]
    assert [r["ref"] for r in remaining["items"]] == ["haoke:3"]
    assert agent_ledger.changes("alice", agent_before)["events"][0]["canonical_ref"] == "haoke:3"
    assert alice.post(API, json={"cursor": remaining["cursor"], "refs": ["haoke:3"]}, headers=CSRF).status_code == 200
    alice.post(API, json=receipt, headers=CSRF)
    assert alice.get(API).get_json()["academic_changes"]["items"] == []
    assert len(bob.get(API).get_json()["academic_changes"]["items"]) == 1


def test_hidden_rows_survive_mark_read_and_history_rollover(isolated_data, monkeypatch):
    client = client_for("alice")
    publish("alice", task(1))
    client.get(API)
    publish("alice", task(1), task(2), task(3))
    first = client.get(API).get_json()["academic_changes"]
    reply = client.post(API, json={"cursor": first["cursor"], "refs": ["haoke:2"]}, headers=CSRF)
    assert reply.get_json()["academic_changes"]["items"] == [{"ref": "haoke:3", "kind": "added"}]
    monkeypatch.setattr(agent_ledger, "MAX_EVENTS", 2)
    publish("alice", task(1), task(2), task(3), task(4), task(5), task(6))
    recent = client.get(API).get_json()["academic_changes"]
    assert recent["incomplete"] and {row["ref"] for row in recent["items"]} == {"haoke:5", "haoke:6"}
    assert agent_ledger.changes("alice", first["cursor"])["resync_required"]


def test_corrupt_read_progress_is_not_overwritten(isolated_data, monkeypatch):
    client = client_for("alice")
    monkeypatch.setattr(dashboard, "_weather_cache", {"siping": {"data": {"ok": True}, "cached_at": 1e11}})
    path = user_dir("alice") / "academic_changes_seen.json"
    write_json_file(path, {"cursor": 42})
    assert client.get(API).status_code == 503
    overview = client.get("/api/bootstrap?view=overview").get_json()
    assert overview["ok"] and "academic_changes" not in overview
    assert read_json_file(path, None) == {"cursor": 42}
    assert dashboard.app.test_client().get(API).status_code == 401


def test_remote_submission_changes_and_personal_edits(isolated_data):
    client = client_for("reader")
    publish("reader", task(1, remote_status="submitted"), task(2, remote_status="pending"), task(3))
    client.get(API)
    publish("reader", task(1, remote_status="pending"), task(2, remote_status="unknown"),
            task(3, "2026-07-18"), task(4))
    publish("reader", task(1, remote_status="pending"), task(2, remote_status="unknown"),
            task(3, "2026-07-18", remote_status="submitted"), task(4))
    agent_ledger.record_local_state("reader", "haoke", 4, action="complete")
    assert client.post("/api/custom/todos", json={"text": "私人笔记"}, headers=CSRF).status_code < 300
    assert client.get(API).get_json()["academic_changes"]["items"] == [{"ref": "haoke:1", "kind": "returned"}]


def test_browser_academic_changes_in_place_and_after_reload(live_app, browser, monkeypatch):
    name = "changesdemo"
    path = user_dir(name) / "haoke_cache.json"
    monkeypatch.setattr(dashboard, "get_haoke_cached_todos", lambda username, **kw: {
        "ok": True, "data": read_json_file(path, []), "cached": True, "has_cache": True, "stale": False,
    })
    page = browser.new_page(viewport={"width": 1366, "height": 840})
    page.goto(f"{live_app}/register")
    page.fill("#register-username", name)
    page.fill("#register-password", "safe-password-42")
    page.click("#register-form button")
    page.wait_for_url(f"{live_app}/")
    page.wait_for_function("window.__bootstrapDone")
    strip = page.locator("#academic-changes")
    dialog = page.locator("#academic-changes-dialog")
    assert not strip.is_visible()
    publish(name, task(1, "2026-07-15"))
    long_title = "课程实验的完整指导书及课堂预习说明" * 7
    extra = {**task(2, item_type="material"), "title": long_title}
    publish(name, task(1, "2026-07-11"), extra)
    page.evaluate("fetchHaokeTodos(false, true)")
    strip.wait_for()
    assert "2 项变化" in strip.inner_text() and "截止提前" in strip.inner_text()
    assert "7月11日" in strip.inner_text()
    assert strip.bounding_box()["height"] <= 44
    page.evaluate("setTodoSourceVisibility('haoke', false)")
    assert not strip.is_visible()
    page.evaluate("setTodoSourceVisibility('haoke', true)")
    page.evaluate("""platformSyncs.canvas = {connection_state:'connected', is_confirmed:false,
        sync_state:'partial_success', unconfirmed_scope_count:2}""")
    strip.click()
    rows = dialog.locator(".ui-button--change-row")
    assert "7月15日 → 7月11日" in rows.first.inner_text()
    assert "新增资料" in rows.last.inner_text()
    assert "2 门课程尚未确认" in dialog.locator('.academic-changes-issue').first.inner_text()
    rows.first.click()
    page.locator("#action-detail-dialog").get_by_text("实验报告 1", exact=True).first.wait_for()
    page.keyboard.press("Escape")
    page.locator("#action-detail-dialog").wait_for(state="hidden")
    assert dialog.is_visible()
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden")
    page.reload()
    strip.wait_for()
    page.set_viewport_size({"width": 320, "height": 680})
    assert strip.bounding_box()["height"] <= 44
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    strip.click()
    assert rows.last.is_visible() and long_title in rows.last.text_content()
    assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
    publish(name, task(1, "2026-07-11"), extra, task(3))
    page.evaluate("fetchHaokeTodos(false, true)")
    page.locator("#academic-changes-read").click()
    dialog.wait_for(state="hidden")
    page.wait_for_function("document.querySelector('.academic-changes-title').textContent === '实验报告 3'")
    strip.click()
    page.locator("#academic-changes-read").click()
    strip.wait_for(state="hidden")
    page.reload()
    page.wait_for_function("window.__bootstrapDone")
    assert not strip.is_visible()
