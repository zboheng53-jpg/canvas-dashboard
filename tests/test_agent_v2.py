from datetime import datetime, timedelta

import agent_auth
import agent_ledger
import agent_refresh
import canvas_auth
import platform_sync
import sync_credibility
import user_paths
from storage import read_json_file, write_json_file
from test_action_workspace import workspace


def bearer(token):
    return {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}


def tool(client, token, name, args=None):
    return client.post(f"/api/agent/v2/tools/{name}", headers=bearer(token), json=args or {})


def mcp_changes(client, token, **arguments):
    result = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "list_changes", "arguments": arguments},
    }).get_json()["result"]
    assert not result["isError"], result["content"]
    return result["structuredContent"], result["content"][0]["text"]


def issue(client, headers, *, name="Muse", mode="read"):
    response = client.post("/api/agent/token-v2", headers=headers, json={"name": name, "mode": mode})
    assert response.status_code == 201
    assert "no-store" in response.headers["Cache-Control"]
    data = response.get_json()
    assert data["connect_card"] and data["guide_url"].endswith("/api/agent/v2/guide")
    return data


def test_multi_pa_tokens_coexist_with_independent_permissions_and_guide(workspace):
    client, headers = workspace
    muse = issue(client, headers, name="Muse", mode="read")
    dsh = issue(client, headers, name="同济 DSH", mode="collaborate")

    # Self-discoverable guide & tool catalog (never 404)
    guide = client.get("/api/agent/v2/guide", headers=bearer(muse["token"]))
    assert guide.status_code == 200
    guide_data = guide.get_json()
    assert guide_data["ok"] and guide_data["connection_mode"] == "read"
    assert "update_assignment" not in guide_data["tools"]
    assert "list_changes" in guide_data["guide_markdown"]
    assert guide_data["polling_recipe"]["poll_arguments"] == {"compact": True, "include_reminders": True}

    catalog = client.get("/api/agent/v2/tools", headers=bearer(dsh["token"]))
    assert catalog.status_code == 200
    assert "update_assignment" in catalog.get_json()["tools"]

    # Both connections stay active simultaneously (no kicking each other out)
    assert tool(client, muse["token"], "get_overview").status_code == 200
    assert tool(client, dsh["token"], "get_overview").status_code == 200

    # Revoking one token does not revoke the other
    tokens = client.get("/api/agent/settings-v2", headers=headers).get_json()["tokens"]
    muse_id = next(t["id"] for t in tokens if t["name"] == "Muse")
    assert client.delete(f"/api/agent/token-v2?id={muse_id}", headers=headers).status_code == 200
    assert tool(client, muse["token"], "get_overview").status_code == 401
    assert tool(client, dsh["token"], "get_overview").status_code == 200


def test_standard_mcp_tools_resources_prompts_and_origin_guard(workspace):
    client, headers = workspace
    issued = issue(client, headers, name="Muse", mode="collaborate")
    token = issued["token"]

    # Cross-origin browser request blocked; GET /mcp returns 405
    assert client.post("/mcp", headers={**bearer(token), "Origin": "https://evil.test"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 403
    assert client.get("/mcp", headers=bearer(token)).status_code == 405

    # Initialize + notifications/initialized
    init = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}
    }).get_json()["result"]
    assert init["protocolVersion"] == "2025-11-25"
    assert init["serverInfo"]["version"] == "2.5.0"
    assert set(init["capabilities"].keys()) == {"tools", "resources", "prompts"}
    assert "免打扰" in init["instructions"]

    notif = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "method": "notifications/initialized", "params": {}
    })
    assert notif.status_code == 202

    # Tools include annotations (and save_preferences for conversational onboarding!)
    listed = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/list"
    }).get_json()["result"]["tools"]
    names = {t["name"] for t in listed}
    assert {"get_overview", "list_changes", "list_tasks", "get_timetable", "get_task",
            "save_preferences", "update_assignment", "refresh_platforms"} == names
    overview_spec = next(t for t in listed if t["name"] == "get_overview")
    assert overview_spec["annotations"]["readOnlyHint"] is False
    assert overview_spec["annotations"]["openWorldHint"] is True
    changes_spec = next(t for t in listed if t["name"] == "list_changes")
    assert changes_spec["annotations"]["readOnlyHint"] is False
    assert changes_spec["inputSchema"]["properties"]["compact"]["default"] is False
    assert changes_spec["inputSchema"]["properties"]["include_reminders"]["default"] is False

    # Call get_overview -> structuredContent + concise readable text + needs_onboarding
    called = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_overview"}
    }).get_json()["result"]
    assert called["isError"] is False
    assert "cursor" in called["structuredContent"]
    assert called["structuredContent"]["needs_onboarding"] is True
    assert "今日课程" in called["content"][0]["text"]

    # Resources & Prompts (including onboarding prompt)
    res_list = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 4, "method": "resources/list"
    }).get_json()["result"]["resources"]
    assert {r["uri"] for r in res_list} == {"canvas://overview", "canvas://preferences", "canvas://health"}

    res_read = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "canvas://preferences"}
    }).get_json()["result"]
    assert res_read["contents"][0]["uri"] == "canvas://preferences"

    onboard_prompt = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 6, "method": "prompts/get", "params": {"name": "onboarding"}
    }).get_json()["result"]
    assert "save_preferences" in onboard_prompt["messages"][0]["content"]["text"]

    prompt_get = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 7, "method": "prompts/get", "params": {"name": "poll_changes", "arguments": {"cursor": "abc:1"}}
    }).get_json()["result"]
    assert "list_changes" in prompt_get["messages"][0]["content"]["text"]
    assert "include_reminders=true" in prompt_get["messages"][0]["content"]["text"]


def test_overview_keeps_undated_tasks_and_realistic_staleness(workspace):
    client, headers = workspace
    path = user_paths.user_dir("alice") / "canvas_cache.json"
    write_json_file(path, [
        {"id": "canvas:assignment:10", "title": "无截止阅读任务", "course": "电路理论", "due_ts": None},
        {"id": "canvas:assignment:11", "title": "实验报告", "course": "电路理论",
         "due_ts": (datetime.now(platform_sync.CST) + timedelta(days=2)).isoformat()},
    ])
    # Zhihuishu synced 16 hours ago should be aging (not stale!)
    write_json_file(path.parent / "zhihuishu_cache.json", {"items": []})
    platform_sync.record_result("alice", "zhihuishu", ok=True, has_cache=True)
    sixteen_hours_ago = (datetime.now(platform_sync.CST) - timedelta(hours=16)).isoformat()
    platform_sync.update("alice", "zhihuishu", lambda v: {**v, "last_success_at": sixteen_hours_ago})

    token = issue(client, headers, name="Muse", mode="read")["token"]
    ov = tool(client, token, "get_overview").get_json()
    undated_titles = [t["title"] for t in ov["tasks_summary"]["undated"]]
    assert "无截止阅读任务" in undated_titles
    assert ov["platforms"]["zhihuishu"]["freshness"] == "aging"
    assert "zhihuishu" not in ov["degraded_sources"]


def test_agent_reads_subtasks_and_canvas_aliases_once_per_overview(workspace, monkeypatch):
    from collections import Counter
    import external_subtasks

    client, headers = workspace
    token = issue(client, headers)["token"]
    folder = user_paths.user_dir("alice")
    write_json_file(folder / "canvas_cache.json", [
        {"id": f"canvas:legacy:{i}", "title": f"任务{i}", "course": "测试", "due_ts": None}
        for i in range(4)
    ])
    write_json_file(folder / "canvas_id_migration.json", {"aliases": {
        "canvas:legacy:0": "old", "old": "canvas:assignment:9",
        "canvas:legacy:1": "canvas:assignment:9",
    }})
    path = folder / "external_subtasks.json"
    write_json_file(path, {
        "canvas:canvas:assignment:9": {"subtasks": [{"text": "映射"}]},
        "canvas:canvas:legacy:1": {"subtasks": [{"text": "直接"}, {"text": "优先"}]},
    })
    reads = Counter()

    def counted(path, default):
        reads[path.name] += 1
        return read_json_file(path, default)

    monkeypatch.setattr(canvas_auth, "read_json_file", counted)
    monkeypatch.setattr(external_subtasks, "read_json_file", counted)
    for expected in ([1, 2, 0, 0], [0, 0, 0, 0]):
        reads.clear()
        rows = tool(client, token, "get_overview").get_json()["tasks_summary"]["undated"]
        assert {row["title"]: row["subtask_count"] for row in rows} == {
            f"任务{i}": count for i, count in enumerate(expected)
        }
        assert reads["external_subtasks.json"] == reads["canvas_id_migration.json"] == 1
        write_json_file(path, {})


def test_preferences_personal_visibility_and_per_token_collaboration(workspace):
    client, headers = workspace
    path = user_paths.user_dir("alice") / "canvas_cache.json"
    write_json_file(path, [{"id": "canvas:assignment:8", "title": "实验", "course": "自动控制",
                           "due_ts": "2026-12-07T10:00:00+08:00", "description": "原说明"}])
    client.post("/api/custom/todos", headers=headers, json={"text": "个人备忘"})

    read_token = issue(client, headers, name="ReadOnly", mode="read")["token"]
    collab_token = issue(client, headers, name="Collab", mode="collaborate")["token"]
    cursor = tool(client, read_token, "list_changes").get_json()["cursor"]

    assert [row["title"] for row in tool(client, read_token, "list_tasks").get_json()["tasks"]] == ["实验"]
    change = {"id": "canvas:assignment:8", "status": "ignored", "note": "记得复习"}
    assert tool(client, read_token, "update_assignment", change).status_code == 403

    response = client.put("/api/agent/settings-v2", headers=headers, json={
        "include_personal": True, "course_priorities": {"自动控制": "high"}, "habit": "周末写报告",
    })
    assert response.status_code == 200

    updated = tool(client, collab_token, "update_assignment", change)
    assert updated.status_code == 200
    data = tool(client, collab_token, "get_task", {"id": change["id"]}).get_json()
    assert (data["status"], data["note"], data["description"], data["priority"]) == ("ignored", "记得复习", "原说明", "high")
    assert read_json_file(path, [])[0]["description"] == "原说明"

    # Both preference update and local assignment ignore appear in list_changes!
    delta = tool(client, read_token, "list_changes", {"cursor": cursor}).get_json()
    assert delta["has_changes"] is True
    assert delta["active_rules"]["habit"] == "周末写报告"
    event_types = [e["type"] for e in delta["events"]]
    assert "preferences_updated" in event_types
    assert "assignment_ignored" in event_types

    # Web completion on canvas_auth also flows into agent_ledger
    cursor2 = delta["cursor"]
    canvas_auth.update_state("alice", "complete", "canvas:assignment:8")
    delta2 = tool(client, read_token, "list_changes", {"cursor": cursor2}).get_json()
    assert any(e["type"] == "assignment_completed" and e["id"] == "canvas:assignment:8" for e in delta2["events"])

    personal = tool(client, read_token, "list_tasks", {"source": "custom"}).get_json()["tasks"]
    assert personal[0]["title"] == "个人备忘"
    assert tool(client, collab_token, "update_assignment", {**change, "id": personal[0]["id"]}).status_code == 404


def test_compact_poll_shrinks_only_quiet_pages_and_advances_over_private_changes(workspace):
    client, headers = workspace
    token = issue(client, headers)["token"]
    write_json_file(user_paths.user_dir("alice") / "haoke_cache.json", [])
    platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)
    baseline = tool(client, token, "get_overview").get_json()
    cursor = baseline["cursor"]
    agent_ledger.record_entity_event("alice", "custom_todo", "created", 1, {"title": "个人事项"})

    full = tool(client, token, "list_changes", {"cursor": cursor})
    regular = full.get_json()
    assert "active_rules" in regular and "platforms" in regular["sync_credibility"]
    assert regular["sync_credibility"]["confirmed_sources"] == ["haoke"]
    assert "compact" not in regular
    short = tool(client, token, "list_changes", {"cursor": cursor, "compact": True})
    assert short.status_code == 200
    page, text = mcp_changes(client, token, cursor=cursor, compact=True)
    assert page == short.get_json() == {
        "compact": True, "cursor": regular["cursor"], "has_changes": False, "has_more": False,
        "events": [], "preferences_version": baseline["preferences_version"],
        "needs_onboarding": baseline["needs_onboarding"],
    }
    assert page["cursor"] != cursor and page["cursor"] in text
    assert "保持静默" in text and "个人事项" not in text
    assert len(short.data) < len(full.data) / 5

    # The advanced cursor still delivers the next visible event and updated preferences.
    saved = tool(client, token, "save_preferences", {"reminder_minutes": 120}).get_json()
    changed, _ = mcp_changes(client, token, cursor=page["cursor"], compact=True)
    assert [ev["type"] for ev in changed["events"]] == ["preferences_updated"]
    assert changed["active_rules"]["reminder_minutes"] == 120
    assert changed["preferences_version"] == saved["preferences_version"]
    assert "compact" not in changed


def test_compact_poll_preserves_bootstrap_and_invalid_cursor_recovery(workspace):
    client, headers = workspace
    token = issue(client, headers)["token"]
    initial, _ = mcp_changes(client, token, compact=True)
    assert "hint" in initial and "active_rules" in initial and "compact" not in initial
    expired, text = mcp_changes(client, token, cursor="wrong:1", compact=True)
    assert expired["resync_required"] and "compact" not in expired
    assert "get_overview" in text and "保持静默" not in text
    assert tool(client, token, "list_changes", {"compact": "false"}).status_code == 400


def test_submission_changes_reach_read_only_agent_once_across_http_and_mcp(workspace):
    client, headers = workspace
    token = issue(client, headers)["token"]
    path = user_paths.user_dir("alice") / "haoke_cache.json"
    task = {"id": 42, "course": "自动控制", "title": "实验报告", "due_ts": "2026-07-18"}

    def publish(**fields):
        seq, started = platform_sync.begin_sync_attempt()
        result = platform_sync.commit_sync_writeback(
            "alice", "haoke", attempt_seq=seq, attempt_started_at=started,
            outcome=sync_credibility.SyncOutcome("haoke", "complete_success", has_cache=True),
            write_cache_fn=lambda: write_json_file(path, [{**task, **fields}]),
        )
        assert result["committed"] and result["cache_written"]

    publish(remote_status="pending")
    cursor = tool(client, token, "get_overview").get_json()["cursor"]
    publish(remote_status="submitted")
    publish(remote_status="graded")  # Same submission state, different upstream spelling.
    page, text = mcp_changes(client, token, cursor=cursor, compact=True)
    assert page["events"] == tool(client, token, "list_changes", {"cursor": cursor}).get_json()["events"]
    event, = page["events"]
    assert event["type"] == "assignment_changed" and event["actor"] == "system"
    assert event["canonical_ref"] == "haoke:42"
    assert (event["old_remote_status"], event["remote_status"]) == ("pending", "submitted")
    assert "pending → submitted" in text and "canonical_ref=haoke:42" in text

    publish(remote_status="returned")
    publish(remote_status="unknown")
    reopened, text = mcp_changes(client, token, cursor=page["cursor"], limit=1, compact=True)
    assert reopened["has_more"] and "submitted → pending" in text
    unknown, text = mcp_changes(client, token, cursor=reopened["cursor"])
    assert not unknown["has_more"] and "pending → unknown" in text
    assert unknown["events"][0]["remote_status"] == "unknown"

    publish(done=True, due_ts="2026-07-16", description="修订要求")
    combined, text = mcp_changes(client, token, cursor=unknown["cursor"])
    deadline, details = combined["events"]
    assert deadline["type"] == "deadline_changed" and deadline["old_due_at"] == task["due_ts"]
    assert deadline["old_remote_status"] == "unknown" and deadline["remote_status"] == "submitted"
    assert details["type"] == "assignment_changed" and "old_remote_status" not in details
    assert text.count("unknown → submitted") == 1
    assert not mcp_changes(client, token, cursor=combined["cursor"])[0]["has_changes"]


def test_legacy_status_baseline_and_deadline_only_transition():
    old = {"title": "作业", "course": "力学", "due_ts": None, "url": "", "description": ""}
    baseline = {"items": {"haoke:1": old}}
    pending = {**old, "remote_status": "pending"}
    events, next_snapshot = agent_ledger._compute_snapshot_diff("haoke", {"haoke:1": pending}, baseline)
    assert not events
    submitted = {**pending, "remote_status": "submitted", "due_ts": "2026-07-18"}
    events, _ = agent_ledger._compute_snapshot_diff("haoke", {"haoke:1": submitted}, next_snapshot)
    (kind, fields), = events
    assert kind == "deadline_changed" and fields["old_due_at"] is None
    assert (fields["old_remote_status"], fields["remote_status"]) == ("pending", "submitted")


def test_ledger_baseline_outage_empty_feed_and_confirmed_removal(workspace):
    client, headers = workspace
    path = user_paths.user_dir("alice") / "haoke_cache.json"
    first = {"id": 1, "title": "原作业", "course": "自动控制", "due_ts": "2026-12-07"}
    other = {"id": 2, "title": "另一项", "course": "自动控制", "due_ts": None}

    def publish(rows):
        write_json_file(path, rows)
        platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)

    publish([first, other])
    token = issue(client, headers)["token"]
    cursor = tool(client, token, "list_changes").get_json()["cursor"]
    publish([])
    publish([])
    assert not tool(client, token, "list_changes", {"cursor": cursor}).get_json()["has_changes"]
    publish([{**first, "due_ts": "2026-12-08"}])
    platform_sync.record_result("alice", "haoke", ok=False, has_cache=True, needs_reauth=True)
    publish([{**first, "due_ts": "2026-12-08"}])
    response = tool(client, token, "list_changes", {"cursor": cursor, "limit": 2}).get_json()
    assert [event["type"] for event in response["events"]] == ["deadline_changed", "platform_offline"]
    assert response["has_more"]
    response = tool(client, token, "list_changes", {"cursor": response["cursor"]}).get_json()
    assert [event["type"] for event in response["events"]] == ["platform_recovered", "assignment_removed"]
    assert agent_ledger.changes("alice", "wrong:1")["resync_required"]
    platform_sync.mark_unconfigured("alice", "haoke")
    assert not agent_ledger.changes("alice", cursor)["events"]
    assert "haoke" not in read_json_file(user_paths.user_dir("alice") / "agent_changes.json", {})["snapshots"]


def test_agent_refresh_and_manual_cooldown(workspace, monkeypatch):
    client, headers = workspace
    token = issue(client, headers)["token"]
    calls = []
    monkeypatch.setattr(agent_refresh.canvas_auth, "start_background_refresh", lambda name: (calls.append(("canvas", name)) or True))
    monkeypatch.setattr(agent_refresh.haoke_client, "start_background_refresh", lambda name: (calls.append(("haoke", name)) or True))
    monkeypatch.setattr(agent_refresh.platform_http, "start_refresh", lambda name, source: (calls.append((source, name)) or True))
    monkeypatch.setattr(agent_refresh.tongji_oj_client, "start_background_refresh", lambda name: (calls.append(("tongjioj", name)) or True))

    now = datetime.now(platform_sync.CST)
    platform_sync.mark_disconnected("alice", "haoke", False)
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=False)
    agent_refresh._refresh("alice", now + timedelta(minutes=2))
    assert calls == [(source, "alice") for source in ("zhixuemeng", "ketangpai", "tongjioj")]

    # Manual refresh respects 5-min cooldown on canvas, triggers connected non-recent platform
    platform_sync.mark_connected("alice", "tongjioj")
    res = tool(client, token, "refresh_platforms", {"sources": ["canvas", "tongjioj", "zhihuishu"]}).get_json()
    assert "canvas" in res["skipped_cooldown"]
    assert "tongjioj" in res["triggered"]
    assert "zhihuishu" in res["worker_managed"]


def test_periodic_refresh_limits_and_isolates_eligible_accounts(workspace, monkeypatch):
    client, headers = workspace
    now = datetime.now(platform_sync.CST)
    calls = []
    monkeypatch.setattr(agent_refresh, "_starters", lambda: {
        "canvas": lambda user: calls.append("canvas") or True,
        "ketangpai": lambda user: calls.append("ketangpai") or True,
        "tongjioj": lambda user: calls.append("tongjioj") or True,
    })
    for source in ("canvas", "ketangpai", "tongjioj"):
        platform_sync.mark_connected("alice", source)
    assert agent_refresh._refresh("alice", now) is None
    issue(client, headers)
    platform_sync.update("alice", "canvas", lambda status: status.update(
        last_attempt_at=(now - timedelta(minutes=14)).isoformat()))
    platform_sync.update("alice", "ketangpai", lambda status: status.update(
        next_retry_at=(now + timedelta(minutes=5)).isoformat()))
    platform_sync.update("alice", "tongjioj", lambda status: status.update(connection_state="needs_reauth"))
    check = agent_refresh._refresh("alice", now)
    assert check["retry_eligible_at"] == {
        "canvas": (now + timedelta(minutes=1)).isoformat(),
        "ketangpai": (now + timedelta(minutes=5)).isoformat(),
    }
    assert calls == []
    agent_refresh._refresh("alice", now + timedelta(minutes=1))
    assert calls == ["canvas"]
    monkeypatch.setattr(agent_auth, "get_token_info", lambda user: {
        "tokens": [{"protocol": 2, "is_expired": True}, {"protocol": 1, "is_expired": False}]})
    agent_refresh._refresh("alice", now + timedelta(hours=1))
    assert calls == ["canvas"]


def _age_complete_sync(source, hours):
    old = (datetime.now(platform_sync.CST) - timedelta(hours=hours)).isoformat()
    write_json_file(user_paths.user_dir("alice") / f"{source}_cache.json", [])
    platform_sync.mark_connected("alice", source)
    platform_sync.record_result("alice", source, ok=True, has_cache=True)
    platform_sync.update("alice", source, lambda status: status.update(
        sync_state="complete_success", data_state="fresh", last_attempt_at=old,
        last_success_at=old, last_complete_sync_at=old))
    return old


def test_mcp_no_events_reports_each_stale_source_and_only_resets_on_success(workspace, monkeypatch):
    client, headers = workspace
    token = issue(client, headers)["token"]
    sources = ("canvas", "ketangpai", "tongjioj")
    previous = {source: _age_complete_sync(source, 7) for source in sources}
    calls = []

    def broken(user):
        calls.append("ketangpai")
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(agent_refresh, "_starters", lambda: {
        "canvas": lambda user: calls.append("canvas") or True,
        "ketangpai": broken,
        "tongjioj": lambda user: calls.append("tongjioj") or False,
    })

    def poll():
        return client.post("/mcp", headers=bearer(token), json={
            "jsonrpc": "2.0", "id": 23, "method": "tools/call",
            "params": {"name": "list_changes", "arguments": {}},
        }).get_json()["result"]

    response = poll()
    data = response["structuredContent"]
    text = response["content"][0]["text"]
    assert not data["has_changes"]
    assert calls == list(sources)
    assert data["refresh_check"]["triggered"] == ["canvas"]
    assert data["refresh_check"]["dispatch_failed"] == ["ketangpai", "tongjioj"]
    assert not data["refresh_check"]["offline_or_unconfigured"]
    assert "保持静默" not in text and "完成前仍以旧缓存为准" in text and "未能入队" in text
    assert "尚无新的尝试记录" in text
    for source in sources:
        alert = data["sync_alerts"][source]
        assert alert["reason"] == "stale" and alert["no_new_attempt_recorded"]
        assert alert["last_complete_sync_at"] == previous[source]
        assert not data["sync_credibility"]["platforms"][source]["is_confirmed"]

    calls.clear()
    monkeypatch.setattr(agent_refresh.http_sync, "is_refreshing", lambda user, source: source == "canvas")
    platform_sync.record_result("alice", "ketangpai", ok=False, has_cache=True)
    platform_sync.record_result("alice", "tongjioj", ok=True, has_cache=True)
    after = poll()["structuredContent"]
    assert calls == []
    assert after["refresh_check"]["already_refreshing"] == ["canvas"]
    assert after["sync_credibility"]["platforms"]["canvas"]["refreshing"]
    assert after["refresh_check"]["skipped_cooldown"] == ["ketangpai"]
    assert after["sync_alerts"]["ketangpai"]["incident_id"] == data["sync_alerts"]["ketangpai"]["incident_id"]
    assert not after["sync_alerts"]["ketangpai"]["no_new_attempt_recorded"]
    assert "tongjioj" not in after["sync_alerts"]
    assert after["sync_credibility"]["platforms"]["tongjioj"]["is_confirmed"]


def test_mcp_catches_missed_timer_before_stale_without_false_alarm(workspace, monkeypatch):
    client, headers = workspace
    token = issue(client, headers)["token"]
    _age_complete_sync("canvas", 3)
    _age_complete_sync("ketangpai", 1)
    calls = []
    monkeypatch.setattr(agent_refresh, "_starters", lambda: {
        "canvas": lambda user: calls.append("canvas") or True,
        "ketangpai": lambda user: calls.append("ketangpai") or True,
    })
    data = tool(client, token, "list_changes").get_json()
    assert calls == ["canvas"]
    assert data["refresh_check"]["triggered"] == ["canvas"]
    assert data["sync_alerts"] == {}
    assert data["sync_credibility"]["platforms"]["canvas"]["is_confirmed"]


def test_mcp_poll_queues_retry_for_connected_degraded_sources(workspace, monkeypatch):
    client, headers = workspace
    token = issue(client, headers)["token"]
    _age_complete_sync("canvas", 7)
    platform_sync.mark_disconnected("alice", "ketangpai", has_cache=False)
    requested = []

    def request_refresh(username, sources=None, status_snapshot=None):
        requested.append((username, sources))
        return {
            "triggered": ["canvas"],
            "skipped_cooldown": [],
            "offline_or_unconfigured": [],
            "worker_managed": [],
        }

    monkeypatch.setattr(agent_refresh, "request_refresh", request_refresh)
    response = tool(client, token, "list_changes").get_json()

    assert requested == [("alice", ["canvas"])]
    assert response["refresh_check"]["triggered"] == ["canvas"]
    assert response["sync_credibility"]["platforms"]["canvas"]["refreshing"] is True
    retry, text = mcp_changes(client, token, cursor=response["cursor"], compact=True)
    assert retry["refresh_check"]["triggered"] == ["canvas"] and "compact" not in retry
    assert "保持静默" not in text and "已排入后台刷新队列" in text

    overview_call = client.post("/mcp", headers=bearer(token), json={
        "jsonrpc": "2.0", "id": 42, "method": "tools/call",
        "params": {"name": "get_overview", "arguments": {}},
    }).get_json()["result"]
    assert requested[-1] == ("alice", ["canvas"])
    assert overview_call["structuredContent"]["refresh_check"]["triggered"] == ["canvas"]
    assert overview_call["structuredContent"]["platforms"]["canvas"]["refreshing"] is True
    assert "完成前仍以旧缓存为准" in overview_call["content"][0]["text"]


def test_conversational_onboarding_save_preferences_and_web_reset(workspace):
    client, headers = workspace
    read_token = issue(client, headers, name="Muse", mode="read")["token"]

    # Initially needs_onboarding=True; read-only token CAN save user-confirmed preferences (not security flags)
    guide_before = client.get("/api/agent/v2/guide", headers=bearer(read_token)).get_json()
    assert guide_before["needs_onboarding"] is True
    assert "对话式建档" in guide_before["guide_markdown"]

    # Cannot smuggle web security boundary include_personal via save_preferences
    rejected = tool(client, read_token, "save_preferences", {"include_personal": True})
    assert rejected.status_code == 400

    saved = tool(client, read_token, "save_preferences", {
        "reminder_minutes": 1440,
        "briefing_time": "08:00",
        "quiet_start": "23:00",
        "quiet_end": "07:30",
        "poll_interval_minutes": 15,
        "notify_channels": "主聊 + Bark",
        "course_priorities": {"电路理论": "high", "工程伦理": "low"},
        "habit": "周末集中写实验报告",
    })
    assert saved.status_code == 200
    saved_prefs = saved.get_json()["preferences"]
    assert saved_prefs["onboarded"] is True
    assert saved_prefs["course_priorities"]["工程伦理"] == "normal"

    # A second client (e.g. DSH) immediately inherits the synced preferences with needs_onboarding=False!
    dsh_token = issue(client, headers, name="同济 DSH", mode="read")["token"]
    guide_after = client.get("/api/agent/v2/guide", headers=bearer(dsh_token)).get_json()
    assert guide_after["needs_onboarding"] is False
    assert guide_after["preferences"]["poll_interval_minutes"] == 15
    assert guide_after["preferences"]["notify_channels"] == "主聊 + Bark"
    assert "不要再次反复盘问" in guide_after["instructions"]
    for forbidden in ("少打扰", "水课", "Muse"):
        assert forbidden not in guide_before["guide_markdown"]
        assert forbidden not in guide_after["guide_markdown"]
        assert forbidden not in guide_after["instructions"]

    # Web user can turn on include_personal, then reset preferences without losing include_personal!
    assert client.put("/api/agent/settings-v2", headers=headers, json={"include_personal": True}).status_code == 200
    reset = client.delete("/api/agent/preferences-v2", headers=headers)
    assert reset.status_code == 200
    reset_prefs = reset.get_json()["preferences"]
    assert reset_prefs["onboarded"] is False
    assert reset_prefs["include_personal"] is True


def test_legacy_mcp_v1_and_exports_are_removed(workspace):
    client, headers = workspace
    v2 = issue(client, headers, name="主力电脑", mode="read")
    assert "连接器" in v2["connect_card"]
    for forbidden in ("少打扰", "水课", "Muse"):
        assert forbidden not in v2["connect_card"]
    for path in (
        "/api/agent/token",
        "/api/agent/export/mcp-script",
        "/api/agent/export/mcp-bundle.zip",
        "/api/agent/export/skill-bundle.zip",
        "/skill/README.md",
        "/api/agent/v1/ping",
        "/api/agent/v1/todos",
    ):
        assert client.get(path).status_code == 404
    assert client.post("/api/agent/token", headers=headers).status_code == 404


def test_prompts_remove_daily_briefing_and_add_review_and_triage_and_harness(workspace):
    client, headers = workspace
    token = issue(client, headers, name="PA", mode="full_collaborate")["token"]

    prompts = client.post("/mcp", headers=bearer(token), json={"jsonrpc": "2.0", "id": 1, "method": "prompts/list"}).get_json()["result"]["prompts"]
    prompt_names = {p["name"] for p in prompts}
    assert prompt_names == {"onboarding", "review_and_triage", "poll_changes"}
    assert "daily_briefing" not in prompt_names

    err = client.post("/mcp", headers=bearer(token), json={"jsonrpc": "2.0", "id": 2, "method": "prompts/get", "params": {"name": "daily_briefing"}}).get_json()
    assert "error" in err

    review_prompt = client.post("/mcp", headers=bearer(token), json={"jsonrpc": "2.0", "id": 3, "method": "prompts/get", "params": {"name": "review_and_triage"}}).get_json()["result"]
    review_text = review_prompt["messages"][0]["content"]["text"]
    assert "days_overdue" in review_text and "days_since_review" in review_text

    guide = client.get("/api/agent/v2/guide", headers=bearer(token)).get_json()
    assert guide["tier"] == "full_collaborate"
    assert "upsert_schedule" in guide["guide_markdown"]
    assert "Single Source of Truth" in guide["instructions"]
    assert "actor" in guide["instructions"]
    assert "每日简报=" not in guide["instructions"]


def test_three_tier_permissions_and_personal_access_boundaries(workspace):
    client, headers = workspace
    client.post("/api/custom/todos", headers=headers, json={"text": "个人待办A"})

    read_tok = issue(client, headers, name="ReadPA", mode="read")["token"]
    acad_tok = issue(client, headers, name="AcadPA", mode="academic_collaborate")["token"]
    full_tok = issue(client, headers, name="FullPA", mode="full_collaborate")["token"]

    # include_personal=False by default: read & academic_collaborate cannot see personal tasks, full_collaborate CAN
    assert tool(client, read_tok, "list_tasks", {"source": "custom"}).get_json()["tasks"] == []
    assert tool(client, acad_tok, "list_tasks", {"source": "custom"}).get_json()["tasks"] == []
    full_custom = tool(client, full_tok, "list_tasks", {"source": "custom"}).get_json()["tasks"]
    assert [t["title"] for t in full_custom] == ["个人待办A"]

    # read & academic_collaborate blocked from full_collaborate tools
    for tok in (read_tok, acad_tok):
        assert tool(client, tok, "create_task", {"title": "越权"}).status_code == 403
        assert tool(client, tok, "manage_tag", {"action": "create", "name": "越权"}).status_code == 403
        assert tool(client, tok, "manage_track", {"action": "create", "name": "越权"}).status_code == 403
        assert tool(client, tok, "upsert_schedule", {"kind": "one_off", "title": "越权", "date": "2026-12-10", "start_time": "10:00", "end_time": "11:00"}).status_code == 403

    # Legacy v2 token (scopes=["read", "write"], no tier) resolves as academic_collaborate, NOT full_collaborate
    raw_legacy = "cda_legacyv2collab12345678901234"
    tok_file = user_paths.user_dir("alice") / "agent_token.json"
    stored = read_json_file(tok_file, {})
    stored["tokens"].append({
        "id": "cda_tok_legacy_collab",
        "name": "LegacyCollab",
        "token_hash": agent_auth._token_hash(raw_legacy),
        "account_id": agent_auth.auth.session_identity("alice")[0],
        "created_at": "2026-10-01T00:00:00+08:00",
        "expires_at": None,
        "scopes": ["read", "write"],
        "protocol": 2,
        "verified_at": "2026-10-01T00:05:00+08:00",
        "last_used_at": None,
        "revoked": False,
    })
    write_json_file(tok_file, stored)
    agent_auth.rebuild_token_index()

    legacy_guide = client.get("/api/agent/v2/guide", headers=bearer(raw_legacy)).get_json()
    assert legacy_guide["tier"] == "academic_collaborate"
    assert "update_assignment" in legacy_guide["tools"]
    assert "create_task" not in legacy_guide["tools"]
    assert tool(client, raw_legacy, "create_task", {"title": "不应允许"}).status_code == 403


def test_full_collaborate_crud_overview_signals_conflicts_and_actor_ledger(workspace):
    import schedule_store

    client, headers = workspace
    now = datetime.now(platform_sync.CST)
    today = now.date()
    tomorrow = today + timedelta(days=1)

    # Seed a course on today's weekday for conflict detection
    schedule_store.save_courses(
        "alice",
        "2026秋",
        today.isoformat(),
        [{
            "id": "AUTO101",
            "name": "自动控制原理",
            "location": "北229",
            "sessions": [{"weekday": today.weekday(), "weeks": [1], "start_time": "14:00", "end_time": "15:35", "location": "北229"}],
        }],
        now.isoformat(),
    )

    # Seed a platform assignment
    write_json_file(user_paths.user_dir("alice") / "canvas_cache.json", [
        {"id": "canvas:hw1", "title": "控制实验1", "course": "自动控制原理", "due_ts": (now - timedelta(days=2)).isoformat()},
    ])

    issued = issue(client, headers, name="FullPA", mode="full_collaborate")
    full_tok = issued["token"]
    cursor = tool(client, full_tok, "list_changes").get_json()["cursor"]

    # 1. Tags: create, rename, reuse
    tag_res = tool(client, full_tok, "manage_tag", {"action": "create", "name": "竞赛", "color": "emerald"})
    assert tag_res.status_code == 200
    tag_id = tag_res.get_json()["tag"]["id"]
    assert tool(client, full_tok, "manage_tag", {"action": "rename", "id": tag_id, "name": "数模竞赛"}).status_code == 200

    # 2. Tracks: create >5 triggers soft_limit_warning
    track_ids = []
    for i in range(1, 7):
        tr = tool(client, full_tok, "manage_track", {
            "action": "create",
            "name": f"主线{i}",
            "objective": f"目标{i}",
            "due_date": (today + timedelta(days=30)).isoformat(),
        })
        assert tr.status_code == 200
        tr_json = tr.get_json()
        track_ids.append(tr_json["track"]["id"])
        if i == 6:
            assert "soft_limit_warning" in tr_json
    assert tool(client, full_tok, "manage_track", {"action": "pause", "id": track_ids[5]}).status_code == 200
    assert tool(client, full_tok, "manage_track", {"action": "review", "id": track_ids[0]}).status_code == 200

    # 3. Tasks: create_task + idempotency + update_task + tracking_state + platform tracking + delete_task
    t1_res = tool(client, full_tok, "create_task", {
        "title": "写数模初稿",
        "due_at": today.isoformat(),
        "tag": "数模竞赛",
        "track_id": track_ids[0],
        "details": "先搭模型框架",
        "request_id": "task-req-1",
    })
    assert t1_res.status_code == 200
    t1 = t1_res.get_json()
    assert t1["tag_id"] == tag_id and t1["tag_name"] == "数模竞赛"
    assert t1["track_id"] == track_ids[0] and t1["track_name"] == "主线1"

    # Idempotent replay
    t1_replay = tool(client, full_tok, "create_task", {
        "title": "写数模初稿",
        "due_at": today.isoformat(),
        "tag": "数模竞赛",
        "track_id": track_ids[0],
        "details": "先搭模型框架",
        "request_id": "task-req-1",
    }).get_json()
    assert t1_replay["id"] == t1["id"]

    # Create a snoozed task (future -> deferred) and a surfaced snoozed task (today -> surfaced_from_snooze)
    t_future = tool(client, full_tok, "create_task", {"title": "未来暂缓项"}).get_json()
    tool(client, full_tok, "update_task", {"id": t_future["id"], "tracking_state": "snoozed", "snooze_until": (today + timedelta(days=3)).isoformat()})
    t_surfaced = tool(client, full_tok, "create_task", {"title": "今日唤醒项"}).get_json()
    tool(client, full_tok, "update_task", {"id": t_surfaced["id"], "tracking_state": "snoozed", "snooze_until": today.isoformat(), "review": True})

    # Conflict check on expected_updated_at
    assert tool(client, full_tok, "update_task", {"id": t_surfaced["id"], "title": "过期写入", "expected_updated_at": "wrong-ts"}).status_code == 409

    # Platform assignment tracking update works, delete_task on platform assignment is blocked (403)
    assert tool(client, full_tok, "update_task", {"id": "canvas:hw1", "tracking_state": "someday", "review": True}).status_code == 200
    assert tool(client, full_tok, "delete_task", {"id": "canvas:hw1"}).status_code == 403

    # 4. Schedule: upsert_schedule requires start_time & end_time (DDL rejected), detects conflict with course, delete_schedule leaves courses intact
    assert tool(client, full_tok, "upsert_schedule", {"kind": "one_off", "title": "纯DDL", "date": today.isoformat()}).status_code == 400
    assert tool(client, full_tok, "upsert_schedule", {"kind": "one_off", "title": "逆序时间", "date": today.isoformat(), "start_time": "15:00", "end_time": "14:00"}).status_code == 400

    sched = tool(client, full_tok, "upsert_schedule", {
        "kind": "one_off",
        "title": "数模讨论",
        "date": today.isoformat(),
        "start_time": "14:30",
        "end_time": "16:00",
        "location": "图书馆",
        "notes": "带笔记本",
        "request_id": "sched-1",
    })
    assert sched.status_code == 200
    sched_data = sched.get_json()
    assert sched_data["overlap"] is True
    assert any(c["kind"] == "course" and c["title"] == "自动控制原理" for c in sched_data["conflicts"])

    sched_tmr = tool(client, full_tok, "upsert_schedule", {
        "kind": "one_off",
        "title": "明日自习",
        "date": tomorrow.isoformat(),
        "start_time": "09:00",
        "end_time": "11:00",
        "notes": "完成初稿",
    }).get_json()

    # get_timetable exposes id, kind, updated_at, notes and tomorrow=True
    tt = tool(client, full_tok, "get_timetable", {"tomorrow": True}).get_json()
    assert len(tt["days"]) == 1
    personal_tmr = tt["days"][0]["time_blocks"][0]
    assert personal_tmr["id"] == sched_tmr["item"]["id"]
    assert personal_tmr["kind"] == "one_off"
    assert personal_tmr["updated_at"] is not None
    assert personal_tmr["notes"] == "完成初稿"

    # 5. get_overview contains today+tomorrow, deferred, surfaced_from_snooze, tracks_summary, custom_tags, and objective signals
    ov = tool(client, full_tok, "get_overview").get_json()
    assert len(ov["days"]) == 2
    assert len(ov["tomorrow_schedule"]) == 1
    assert [t["name"] for t in ov["custom_tags"]] == ["数模竞赛"]
    assert any(t["id"] == t_future["id"] for t in ov["tasks_summary"]["deferred"])
    assert any(t["id"] == "canvas:hw1" for t in ov["tasks_summary"]["deferred"])
    assert any(t["id"] == t_surfaced["id"] for t in ov["tasks_summary"]["surfaced_from_snooze"])
    assert any(tr["id"] == track_ids[0] and tr["days_since_review"] == 0 for tr in ov["tracks_summary"])
    surfaced_row = next(t for t in ov["tasks_summary"]["surfaced_from_snooze"] if t["id"] == t_surfaced["id"])
    assert surfaced_row["days_since_review"] == 0
    assert surfaced_row["created_at"] is not None

    # 6. Track-linked task update (completion touches track progress) and deletion, plus delete_schedule & manage_tag(delete)
    assert tool(client, full_tok, "update_task", {"id": t1["id"], "status": "completed", "review": True}).status_code == 200
    ov_after_complete = tool(client, full_tok, "get_overview").get_json()
    tr1_after = next(tr for tr in ov_after_complete["tracks_summary"] if tr["id"] == track_ids[0])
    assert tr1_after["completed_count"] == 1
    assert tr1_after["last_progress_at"] is not None

    t_track_del = tool(client, full_tok, "create_task", {"title": "待删主线步骤", "track_id": track_ids[0]}).get_json()
    assert tool(client, full_tok, "delete_task", {"id": t_track_del["id"]}).status_code == 200

    assert tool(client, full_tok, "delete_schedule", {"kind": "one_off", "id": sched_data["item"]["id"]}).status_code == 200
    assert len(schedule_store.load_courses("alice")["courses"]) == 1
    assert tool(client, full_tok, "delete_task", {"id": t_future["id"]}).status_code == 200
    assert tool(client, full_tok, "manage_tag", {"action": "delete", "id": tag_id}).status_code == 200

    # 7. list_changes carries actor=f"agent:{token_id}" (no actor="web" leaks) and no duplicate tag/track events
    changes = tool(client, full_tok, "list_changes", {"cursor": cursor}).get_json()
    assert changes["has_changes"] is True
    tok_id = ov["token_id"]
    assert tok_id and all(ev["actor"] == f"agent:{tok_id}" for ev in changes["events"])
    assert sum(1 for ev in changes["events"] if ev["type"] == "tag_created") == 1
    assert sum(1 for ev in changes["events"] if ev["type"] == "track_created") == 6
    ev_types = {ev["type"] for ev in changes["events"]}
    assert {"tag_created", "track_created", "custom_todo_created", "schedule_item_created", "schedule_item_deleted"} <= ev_types


def test_agent_v2_item_type_propagation_and_list_tasks_filtering(workspace):
    client, headers = workspace
    user_dir = user_paths.user_dir("alice")
    due_future = (datetime.now(platform_sync.CST) + timedelta(days=3)).isoformat()
    write_json_file(
        user_dir / "haoke_cache.json",
        [
            {"id": 1, "title": "第一章作业", "course": "高数", "due_ts": due_future, "item_type": "assignment", "remote_status": "pending"},
            {"id": 2, "title": "课堂小测", "course": "高数", "due_ts": due_future, "item_type": "quiz", "remote_status": "pending"},
            {"id": 3, "title": "第三周课件", "course": "高数", "due_ts": due_future, "item_type": "material", "remote_status": "pending"},
            {"id": 4, "title": "课程通知", "course": "高数", "due_ts": None, "item_type": "notice", "remote_status": "unknown"},
            {"id": 5, "title": "随堂签到", "course": "高数", "due_ts": due_future, "item_type": "checkin", "remote_status": "pending"},
        ],
    )
    write_json_file(
        user_dir / "canvas_cache.json",
        [
            {"id": "canvas:assignment:88", "title": "Canvas 实验", "course": "计网", "due_ts": due_future, "item_type": "assignment", "remote_status": "unknown"},
        ],
    )

    collab_tok = issue(client, headers, name="ItemTypeAgent", mode="academic_collaborate")["token"]

    # 1. MCP tools/list exposes item_type enum in list_tasks schema
    listed_tools = client.post("/mcp", headers=bearer(collab_tok), json={
        "jsonrpc": "2.0", "id": 10, "method": "tools/list"
    }).get_json()["result"]["tools"]
    list_tasks_spec = next(t for t in listed_tools if t["name"] == "list_tasks")
    item_type_schema = list_tasks_spec["inputSchema"]["properties"]["item_type"]
    assert set(item_type_schema["enum"]) >= {"assignment", "exam", "quiz", "checkin", "material", "notice", "discussion", "other"}

    # 2. list_tasks propagates item_type on every item
    all_tasks = tool(client, collab_tok, "list_tasks").get_json()["tasks"]
    by_id = {t["id"]: t for t in all_tasks}
    assert by_id["haoke:1"]["item_type"] == "assignment"
    assert by_id["haoke:2"]["item_type"] == "quiz"
    assert by_id["haoke:3"]["item_type"] == "material"
    assert by_id["haoke:4"]["item_type"] == "notice"
    assert by_id["haoke:5"]["item_type"] == "checkin"
    assert by_id["canvas:assignment:88"]["item_type"] == "assignment"

    # 3. list_tasks supports filtering by item_type and rejects invalid values
    quizzes = tool(client, collab_tok, "list_tasks", {"item_type": "quiz"}).get_json()["tasks"]
    assert [t["id"] for t in quizzes] == ["haoke:2"]
    materials = tool(client, collab_tok, "list_tasks", {"item_type": "material"}).get_json()["tasks"]
    assert [t["id"] for t in materials] == ["haoke:3"]
    assignments = tool(client, collab_tok, "list_tasks", {"item_type": "assignment"}).get_json()["tasks"]
    assert {t["id"] for t in assignments} == {"haoke:1", "canvas:assignment:88"}
    assert tool(client, collab_tok, "list_tasks", {"item_type": "invalid_kind"}).status_code == 400

    # 4. get_task, get_overview, and update_assignment all preserve item_type
    detail = tool(client, collab_tok, "get_task", {"id": "haoke:3"}).get_json()
    assert detail["item_type"] == "material"

    overview = tool(client, collab_tok, "get_overview").get_json()
    ov_by_id = {t["id"]: t for t in overview["tasks"]}
    assert ov_by_id["haoke:2"]["item_type"] == "quiz"
    assert ov_by_id["haoke:4"]["item_type"] == "notice"

    upd = tool(client, collab_tok, "update_assignment", {"id": "haoke:2", "status": "completed"}).get_json()
    assert upd["item_type"] == "quiz"
    assert upd["remote_status"] == "pending"
    assert upd["unsubmitted_warning"] is True
    assert upd["sync_cursor"]


def test_agent_v2_exposes_holiday_and_makeup_schedule_semantics(workspace, tmp_path, monkeypatch):
    import schedule_store
    from services import academic as academic_service

    client, headers = workspace
    hol_path = tmp_path / "holiday_cache.json"
    monkeypatch.setattr(academic_service, "_HOLIDAY_CACHE_FILE", hol_path)
    write_json_file(
        hol_path,
        {
            "holidays": [
                {"name": "元旦", "begin_day": "2027-01-01", "end_day": "2027-01-03"},
            ],
            "makeups": [
                {"date": "2027-05-08", "follows_weekday": 2, "name": "劳动节调休补课（按周三课表）"},
            ],
        },
    )

    # Friday course (weekday=4, active week 16 = 2027-01-01) and Wednesday course (weekday=2, active week 11 = 2027-05-08)
    schedule_store.save_courses(
        "alice",
        "2026-2027学年",
        "2026-09-14",
        [
            {
                "name": "力学原理A",
                "sessions": [{"weekday": 4, "start_time": "10:00", "end_time": "11:35", "weeks": [16]}],
            },
            {
                "name": "自动控制原理",
                "sessions": [{"weekday": 2, "start_time": "08:00", "end_time": "09:35", "weeks": list(range(1, 50))}],
            },
        ],
        "2027-01-01T00:00:00+08:00",
    )

    full_tok = issue(client, headers, name="MuseFull", mode="full_collaborate")["token"]
    # Add a personal one-off appointment on holiday 2027-01-01
    assert tool(client, full_tok, "upsert_schedule", {
        "kind": "one_off",
        "title": "自习复习",
        "date": "2027-01-01",
        "start_time": "14:00",
        "end_time": "16:00",
    }).status_code == 200

    # 1. Holiday: regular course is marked suspended_by_holiday and omitted from effective_time_blocks,
    #    while personal one-off remains in effective_time_blocks.
    tt_hol = tool(client, full_tok, "get_timetable", {"start": "2027-01-01", "end": "2027-01-01"}).get_json()
    day_hol = tt_hol["days"][0]
    assert day_hol["is_holiday"] is True
    assert day_hol["holiday_name"] == "元旦"
    assert day_hol["classes_suspended"] is True
    course_blocks = [b for b in day_hol["time_blocks"] if b["kind"] == "course"]
    assert len(course_blocks) == 1
    assert course_blocks[0]["suspended_by_holiday"] is True
    assert [b["title"] for b in day_hol["effective_time_blocks"]] == ["自习复习"]

    # 2. Makeup workday (Saturday 2027-05-08 follows Wednesday): surfaces Wednesday's course!
    tt_makeup = tool(client, full_tok, "get_timetable", {"start": "2027-05-08", "end": "2027-05-08"}).get_json()
    day_makeup = tt_makeup["days"][0]
    assert day_makeup["is_holiday"] is False
    assert day_makeup["is_makeup_workday"] is True
    assert day_makeup["follows_weekday"] == 2
    assert len(day_makeup["makeup_course_blocks"]) == 1
    assert day_makeup["makeup_course_blocks"][0]["title"] == "自动控制原理"
    assert day_makeup["makeup_course_blocks"][0]["is_makeup_course"] is True
    assert any(b["title"] == "自动控制原理" for b in day_makeup["effective_time_blocks"])

    # 3. get_overview & /api/term expose calendar fields and effective schedules
    ov = tool(client, full_tok, "get_overview").get_json()
    assert "today_calendar" in ov and "tomorrow_calendar" in ov and "term_week" in ov
    assert "today_effective_schedule" in ov and "tomorrow_effective_schedule" in ov
    term_resp = client.get("/api/term", headers=headers).get_json()
    assert term_resp["ok"] is True
    assert "is_makeup_workday" in term_resp and "classes_suspended" in term_resp


def test_agent_v2_list_tasks_ids_and_anti_zombie_reconcile(workspace):
    client, headers = workspace
    user_dir = user_paths.user_dir("alice")
    due_future = (datetime.now(platform_sync.CST) + timedelta(days=3)).isoformat()

    write_json_file(
        user_dir / "canvas_cache.json",
        [
            {"id": "canvas:assignment:101", "title": "力学作业25", "course": "力学", "due_ts": due_future, "remote_status": "submitted"},
            {"id": "canvas:assignment:102", "title": "概率论作业", "course": "概率论", "due_ts": due_future, "remote_status": "pending"},
            {"id": "canvas:assignment:103", "title": "电路作业", "course": "电路", "due_ts": due_future, "remote_status": "pending"},
        ],
    )
    platform_sync.mark_connected("alice", "canvas")
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=True)
    # Mark haoke connected + degraded/unconfirmed so missing haoke items must defer rather than archive
    platform_sync.mark_connected("alice", "haoke")
    platform_sync.record_result("alice", "haoke", ok=False, error_code="timeout", error_message="timeout", has_cache=False)

    read_tok = issue(client, headers, name="WatchHook", mode="read")["token"]
    full_tok = issue(client, headers, name="MuseMain", mode="full_collaborate")["token"]

    # Create a personal todo in Qishu
    created = tool(client, full_tok, "create_task", {"title": "剪头发", "due_at": "2027-01-10"}).get_json()
    assert created["sync_cursor"]
    custom_id = created["id"]

    # Mark assignment 103 completed in Qishu
    upd = tool(client, full_tok, "update_assignment", {"id": "canvas:assignment:103", "status": "completed"}).get_json()
    assert upd["sync_cursor"]

    # 1. list_tasks(ids=...) returns completed + pending items by default and reports missing_ids
    batch = tool(client, full_tok, "list_tasks", {
        "ids": ["canvas:assignment:101", "canvas:assignment:103", custom_id, "canvas:assignment:9999"]
    }).get_json()
    assert {t["canonical_ref"] for t in batch["tasks"]} == {"canvas:assignment:101", "canvas:assignment:103", custom_id}
    assert batch["missing_ids"] == ["canvas:assignment:9999"]
    assert batch["sync_cursor"]

    # 2. Read-only reconcile dry-run detects all anti-zombie cases accurately
    future_ts = (datetime.now(platform_sync.CST) + timedelta(hours=1)).isoformat()
    past_ts = (datetime.now(platform_sync.CST) - timedelta(days=2)).isoformat()
    rec_payload = {
        "items": [
            {"canonical_ref": "canvas:assignment:101", "client_status": "pending", "client_updated_at": future_ts},
            {"canonical_ref": "canvas:assignment:103", "client_status": "pending", "client_updated_at": past_ts},
            {"canonical_ref": "canvas:assignment:102", "client_status": "completed", "client_updated_at": future_ts},
            {"canonical_ref": custom_id, "client_status": "completed", "client_updated_at": future_ts},
            {"canonical_ref": "canvas:assignment:9999", "client_status": "pending"},
            {"canonical_ref": "haoke:777", "client_status": "pending"},
        ]
    }
    rec_read = client.post("/api/agent/v2/reconcile", headers=bearer(read_tok), json=rec_payload)
    assert rec_read.status_code == 200
    rec_data = rec_read.get_json()
    by_ref = {r["canonical_ref"]: r for r in rec_data["results"]}
    assert by_ref["canvas:assignment:101"]["decision"] == "close_on_client"
    assert by_ref["canvas:assignment:101"]["reason"] == "platform_submitted"
    assert by_ref["canvas:assignment:103"]["decision"] == "close_on_client"
    assert by_ref["canvas:assignment:103"]["reason"] == "qishu_closed"
    assert by_ref["canvas:assignment:102"]["decision"] == "push_to_qishu"
    # Read token with include_personal=False must NOT report custom todo as missing/archive!
    assert by_ref[custom_id]["decision"] == "inaccessible"
    assert by_ref["canvas:assignment:9999"]["decision"] == "archive_missing"
    assert by_ref["haoke:777"]["decision"] == "defer_degraded"

    # 3. Read token cannot apply_client_updates=True
    assert client.post(
        "/api/agent/v2/reconcile",
        headers=bearer(read_tok),
        json={**rec_payload, "apply_client_updates": True},
    ).status_code == 403

    # 4. Full collaborate token with apply_client_updates=True kills zombies on Qishu atomically!
    rec_apply = client.post(
        "/api/agent/v2/reconcile",
        headers=bearer(full_tok),
        json={**rec_payload, "apply_client_updates": True},
    )
    assert rec_apply.status_code == 200
    apply_data = rec_apply.get_json()
    apply_by_ref = {r["canonical_ref"]: r for r in apply_data["results"]}
    assert apply_by_ref["canvas:assignment:102"]["applied"] is True
    assert apply_by_ref["canvas:assignment:102"]["qishu_effective_status"] == "completed"
    assert apply_by_ref[custom_id]["applied"] is True
    assert apply_by_ref[custom_id]["qishu_effective_status"] == "completed"
    assert apply_data["summary"]["applied_to_qishu"] == 2

    # Verify Qishu actually persisted both completions!
    verify_102 = tool(client, full_tok, "get_task", {"id": "canvas:assignment:102"}).get_json()
    verify_custom = tool(client, full_tok, "get_task", {"id": custom_id}).get_json()
    assert verify_102["status"] == "completed"
    assert verify_custom["status"] == "completed"

    # 5. Reopening on Qishu Web strictly newer than client completion -> reopen_on_client
    tool(client, full_tok, "update_task", {"id": custom_id, "status": "pending"})
    rec_reopen = client.post(
        "/api/agent/v2/reconcile",
        headers=bearer(full_tok),
        json={"items": [{"canonical_ref": custom_id, "client_status": "completed", "client_updated_at": past_ts}]},
    ).get_json()
    assert rec_reopen["results"][0]["decision"] == "reopen_on_client"

    # 5b. Closed-vs-closed conflicts MUST NEVER reopen to pending, and platform_submitted beats ignored!
    tool(client, full_tok, "update_assignment", {"id": "canvas:assignment:103", "status": "ignored"})
    rec_closed_conflict = client.post(
        "/api/agent/v2/reconcile",
        headers=bearer(full_tok),
        json={
            "items": [
                # Qishu is ignored (newer), client is completed (older) -> close_on_client(ignored), NEVER reopen!
                {"canonical_ref": "canvas:assignment:103", "client_status": "completed", "client_updated_at": past_ts},
                # Duplicate canonical_ref in same batch -> deduplicated!
                {"canonical_ref": "canvas:assignment:103", "client_status": "completed", "client_updated_at": past_ts},
                # Upstream submitted beats client ignored -> close_on_client(completed), NEVER hidden or reopened!
                {"canonical_ref": "canvas:assignment:101", "client_status": "ignored", "client_updated_at": future_ts},
            ]
        },
    ).get_json()
    assert rec_closed_conflict["summary"]["total"] == 2
    assert len(rec_closed_conflict["results"]) == 2
    cc_by_ref = {r["canonical_ref"]: r for r in rec_closed_conflict["results"]}
    assert cc_by_ref["canvas:assignment:103"]["decision"] == "close_on_client"
    assert cc_by_ref["canvas:assignment:103"]["target_status"] == "ignored"
    assert cc_by_ref["canvas:assignment:101"]["decision"] == "close_on_client"
    assert cc_by_ref["canvas:assignment:101"]["reason"] == "platform_submitted"
    assert cc_by_ref["canvas:assignment:101"]["target_status"] == "completed"

    # 6. Empty items & invalid payload edge cases
    assert client.post("/api/agent/v2/reconcile", headers=bearer(read_tok), json={"items": []}).status_code == 200
    assert client.post("/api/agent/v2/reconcile", headers=bearer(read_tok), json={"items": [{"canonical_ref": "x", "client_status": "bogus"}]}).status_code == 400
    assert client.post("/api/agent/v2/reconcile", headers=bearer(read_tok), json={"items": "not-a-list"}).status_code == 400

