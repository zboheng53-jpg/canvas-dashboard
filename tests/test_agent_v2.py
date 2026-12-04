from datetime import datetime, timedelta

import agent_auth
import agent_ledger
import agent_refresh
import platform_sync
import user_paths
from storage import read_json_file, write_json_file
from test_action_workspace import workspace


def bearer(token):
    return {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}


def tool(client, token, name, args=None):
    return client.post(f"/api/agent/v2/tools/{name}", headers=bearer(token), json=args or {})


def issue(client, headers):
    response = client.post("/api/agent/token-v2", headers=headers, json={})
    assert response.status_code == 201
    assert "no-store" in response.headers["Cache-Control"]
    return response.get_json()["token"]


def test_v2_cutover_waits_for_a_successful_read_and_retires_old_credentials(workspace):
    client, headers = workspace
    old_token = agent_auth.create_token("alice", scopes=["read", "write", "delete"])
    pending = issue(client, headers)
    assert client.get("/api/agent/v1/ping", headers=bearer(old_token)).status_code == 200
    assert client.get("/api/agent/v1/ping", headers=bearer(pending)).status_code == 401
    assert tool(client, old_token, "get_overview").status_code == 401

    rpc = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}
    started = client.post("/mcp", json=rpc, headers=bearer(pending))
    assert started.get_json()["result"]["protocolVersion"] == "2025-11-25"
    assert tool(client, pending, "get_task", {"id": "not-found"}).status_code == 404
    assert client.get("/api/agent/v1/ping", headers=bearer(old_token)).status_code == 200

    listed = client.post("/mcp", headers=bearer(pending), json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/list",
    }).get_json()["result"]["tools"]
    assert len(listed) == 6
    assert client.get("/api/agent/v1/ping", headers=bearer(old_token)).status_code == 200
    verified = client.post("/mcp", headers=bearer(pending), json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_overview"},
    }).get_json()["result"]
    assert verified["isError"] is False
    assert "cursor" in verified["structuredContent"]
    assert tool(client, pending, "get_overview").status_code == 200
    assert client.get("/api/agent/v1/ping", headers=bearer(old_token)).status_code == 401
    assert agent_auth.resolve_token(old_token) is None
    assert client.post("/api/agent/token", headers=headers, json={}).status_code == 410

    replacement = issue(client, headers)
    assert tool(client, pending, "get_overview").status_code == 200
    assert tool(client, replacement, "list_changes").status_code == 200
    assert tool(client, pending, "get_overview").status_code == 401


def test_mcp_modern_discovery_validates_mirrored_headers_and_origin(workspace):
    client, headers = workspace
    token = issue(client, headers)
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1.0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }}}
    transport = {**bearer(token), "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"}
    assert client.post("/mcp", headers={**transport, "Origin": "https://elsewhere.test"}, json=rpc).status_code == 403
    invalid = client.post("/mcp", headers={**transport, "Mcp-Method": "tools/list"}, json=rpc)
    assert invalid.status_code == 400 and invalid.get_json()["error"]["code"] == -32020
    result = client.post("/mcp", headers=transport, json=rpc).get_json()["result"]
    assert result["resultType"] == "complete" and result["supportedVersions"] == ["2026-07-28"]
    assert client.get("/mcp", headers=bearer(token)).status_code == 405


def test_preferences_limit_personal_visibility_and_light_collaboration(workspace):
    client, headers = workspace
    path = user_paths.user_dir("alice") / "canvas_cache.json"
    write_json_file(path, [{"id": "canvas:assignment:8", "title": "实验", "course": "自动控制",
                           "due_ts": "2026-12-07T10:00:00+08:00", "description": "原说明"}])
    client.post("/api/custom/todos", headers=headers, json={"text": "个人备忘"})
    token = issue(client, headers)
    assert [row["title"] for row in tool(client, token, "list_tasks").get_json()["tasks"]] == ["实验"]
    change = {"id": "canvas:assignment:8", "status": "ignored", "note": "记得复习", "user_requested": True}
    assert tool(client, token, "update_assignment", change).status_code == 403
    response = client.put("/api/agent/settings-v2", headers=headers, json={
        "mode": "collaborate", "include_personal": True, "course_priorities": {"自动控制": "high"},
    })
    assert response.status_code == 200
    assert tool(client, token, "update_assignment", {**change, "user_requested": False}).status_code == 403
    updated = tool(client, token, "update_assignment", change)
    assert updated.status_code == 200
    data = tool(client, token, "get_task", {"id": change["id"]}).get_json()
    assert (data["status"], data["note"], data["description"], data["priority"]) == ("ignored", "记得复习", "原说明", "high")
    assert read_json_file(path, [])[0]["description"] == "原说明"
    personal = tool(client, token, "list_tasks", {"source": "custom"}).get_json()["tasks"]
    assert personal[0]["title"] == "个人备忘"
    assert tool(client, token, "update_assignment", {**change, "id": personal[0]["id"]}).status_code == 404


def test_ledger_baseline_outage_empty_feed_and_confirmed_removal(workspace):
    client, headers = workspace
    path = user_paths.user_dir("alice") / "haoke_cache.json"
    first = {"id": 1, "title": "原作业", "course": "自动控制", "due_ts": "2026-12-07"}
    other = {"id": 2, "title": "另一项", "course": "自动控制", "due_ts": None}

    def publish(rows):
        write_json_file(path, rows)
        platform_sync.record_result("alice", "haoke", ok=True, has_cache=True)

    publish([first, other])
    token = issue(client, headers)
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


def test_agent_refresh_reuses_bounded_platform_starters_for_connected_accounts(workspace, monkeypatch):
    client, headers = workspace
    issue(client, headers)
    calls = []
    monkeypatch.setattr(agent_refresh.canvas_auth, "start_background_refresh", lambda name: calls.append(("canvas", name)))
    monkeypatch.setattr(agent_refresh.haoke_client, "start_background_refresh", lambda name: calls.append(("haoke", name)))
    monkeypatch.setattr(agent_refresh.platform_http, "start_refresh", lambda name, source: calls.append((source, name)))
    monkeypatch.setattr(agent_refresh.tongji_oj_client, "start_background_refresh", lambda name: calls.append(("tongjioj", name)))
    now = datetime.now(platform_sync.CST)
    platform_sync.mark_disconnected("alice", "haoke", False)
    platform_sync.record_result("alice", "canvas", ok=True, has_cache=False)
    agent_refresh._refresh("alice", now + timedelta(minutes=2))
    assert calls == [(source, "alice") for source in ("zhixuemeng", "ketangpai", "tongjioj")]
