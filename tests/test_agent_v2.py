from datetime import datetime, timedelta

import agent_auth
import agent_ledger
import agent_refresh
import canvas_auth
import platform_sync
import user_paths
from storage import read_json_file, write_json_file
from test_action_workspace import workspace


def bearer(token):
    return {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}


def tool(client, token, name, args=None):
    return client.post(f"/api/agent/v2/tools/{name}", headers=bearer(token), json=args or {})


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
    assert overview_spec["annotations"]["readOnlyHint"] is True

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


def test_overview_keeps_undated_tasks_and_realistic_staleness(workspace):
    client, headers = workspace
    path = user_paths.user_dir("alice") / "canvas_cache.json"
    write_json_file(path, [
        {"id": "canvas:assignment:10", "title": "无截止阅读任务", "course": "电路理论", "due_ts": None},
        {"id": "canvas:assignment:11", "title": "实验报告", "course": "电路理论",
         "due_ts": (datetime.now(platform_sync.CST) + timedelta(days=2)).isoformat()},
    ])
    # Zhihuishu synced 16 hours ago should be aging (not stale!)
    platform_sync.record_result("alice", "zhihuishu", ok=True, has_cache=True)
    sixteen_hours_ago = (datetime.now(platform_sync.CST) - timedelta(hours=16)).isoformat()
    platform_sync.update("alice", "zhihuishu", lambda v: {**v, "last_success_at": sixteen_hours_ago})

    token = issue(client, headers, name="Muse", mode="read")["token"]
    ov = tool(client, token, "get_overview").get_json()
    undated_titles = [t["title"] for t in ov["tasks_summary"]["undated"]]
    assert "无截止阅读任务" in undated_titles
    assert ov["platforms"]["zhihuishu"]["freshness"] == "aging"
    assert "zhihuishu" not in ov["degraded_sources"]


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

