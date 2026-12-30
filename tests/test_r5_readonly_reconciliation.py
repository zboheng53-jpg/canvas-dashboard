"""R5 Part B tests for strictly read-only 6-platform reconciliation and test-mapping."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from cryptography.fernet import Fernet
import pytest
import requests

from scripts import recommend_tests
from scripts import reconcile_platforms_readonly as recon
from time_semantics import SHANGHAI_TZ

ROOT = Path(__file__).resolve().parents[1]
FIXED_NOW = datetime(2026, 6, 10, 12, 0, 0, tzinfo=SHANGHAI_TZ)


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data: Any = None,
        text: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        if text is not None:
            self.text = text
        elif json_data is not None:
            self.text = json.dumps(json_data, ensure_ascii=False)
        else:
            self.text = ""
        self.headers = headers or ({"Content-Type": "application/json"} if json_data is not None else {"Content-Type": "text/plain"})

    def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


class _FakeCookieJar(dict):
    def set(self, name: str, value: str, **kwargs: Any) -> None:
        self[name] = value


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.headers: dict[str, str] = {}
        self.cookies = _FakeCookieJar()
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": "GET", "url": url, "kwargs": kwargs})
        return self._handler("GET", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": "POST", "url": url, "kwargs": kwargs})
        return self._handler("POST", url, kwargs)

    def close(self) -> None:
        return None


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    """Return {rel_posix_path: (size, mtime_ns, sha256)} for every file under root."""
    snap: dict[str, tuple[int, int, str]] = {}
    if not root.exists():
        return snap
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            snap[rel + "/"] = (0, 0, "DIR")
        else:
            data = path.read_bytes()
            stat = path.stat()
            snap[rel] = (stat.st_size, stat.st_mtime_ns, hashlib.sha256(data).hexdigest())
    return snap


def _make_jwt(username: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"username": username}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{header}.{payload}.sig"


def _seed_full_six_platform_user(tmp_path: Path, username: str = "alice") -> tuple[Path, dict[str, _FakeSession], dict[str, str]]:
    """Seed an isolated data_dir with all 6 platforms configured & matching mocked upstream."""
    data_dir = tmp_path / "data"
    u_dir = data_dir / "users" / username
    u_dir.mkdir(parents=True)

    master_key = Fernet.generate_key()
    (data_dir / ".encryption_key").write_bytes(master_key)
    fernet = Fernet(master_key)

    secrets_used = {
        "canvas_url": "https://canvas.tongji.edu.cn/feeds/calendars/user_SUPER_SECRET_TOKEN_999.ics",
        "haoke_pwd": "HaokeSuperSecret#42",
        "zxm_token": _make_jwt("2350001"),
        "ktp_token": "ktp-secret-token-777",
        "zhs_cookie": "zhs-cookie-secret-555",
        "oj_cookie": "oj-session-secret-888",
    }

    (data_dir / "users.json").write_text(
        json.dumps({username: {"account_id": "acc_alice_01"}}, ensure_ascii=False),
        encoding="utf-8",
    )

    config = {
        "calendar_feed_url": secrets_used["canvas_url"],
        "haoke_username": "2350001",
        "haoke_password_encrypted": fernet.encrypt(secrets_used["haoke_pwd"].encode("utf-8")).decode("ascii"),
        "zhixuemeng_token_encrypted": fernet.encrypt(secrets_used["zxm_token"].encode("utf-8")).decode("ascii"),
        "ketangpai_token_encrypted": fernet.encrypt(secrets_used["ktp_token"].encode("utf-8")).decode("ascii"),
        "tongjioj_cookies_encrypted": fernet.encrypt(
            json.dumps({"ci_session": secrets_used["oj_cookie"]}).encode("utf-8")
        ).decode("ascii"),
    }
    (u_dir / "config.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

    # Zhihuishu read-only API session metadata
    (u_dir / "zhihuishu_api_meta.json").write_text(
        json.dumps(
            {
                "cookies_encrypted": fernet.encrypt(
                    json.dumps([{"name": "SESSION", "value": secrets_used["zhs_cookie"]}]).encode("utf-8")
                ).decode("ascii"),
                "course_meta": [
                    {
                        "course": "线性代数",
                        "recruitAndCourseId": "r100",
                        "classId": "c200",
                        "course_id": "r100/c200",
                    }
                ],
                "updated_at": FIXED_NOW.timestamp(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Platform sync statuses (all confirmed)
    sync_status = {
        "version": 1,
        "platforms": {
            p: {
                "connection_state": "connected",
                "data_state": "fresh",
                "sync_state": "complete_success",
                "last_attempt_at": FIXED_NOW.isoformat(),
                "last_success_at": FIXED_NOW.isoformat(),
                "last_complete_sync_at": FIXED_NOW.isoformat(),
                "calendar_eligible": True,
                "directory_confirmed": True,
                "expected_scope_count": 1,
                "confirmed_scopes": [{"id": "s1", "name": "Scope 1"}],
                "unconfirmed_scopes": [],
            }
            for p in recon.PLATFORMS
        },
    }
    (u_dir / "platform_sync_status.json").write_text(json.dumps(sync_status, ensure_ascii=False), encoding="utf-8")

    # System caches for all 6 platforms (matching upstream + 1 retained item on Canvas)
    (u_dir / "canvas_cache.json").write_text(
        json.dumps(
            [
                {
                    "id": "canvas:assignment:101",
                    "title": "Canvas Lab 1",
                    "course": "操作系统",
                    "due_ts": "2026-06-15T23:59:00+08:00",
                    "due_date_only": False,
                    "remote_status": "unknown",
                },
                {
                    "id": "canvas:assignment:102",
                    "title": "Canvas Reading",
                    "course": "操作系统",
                    "due_ts": "2026-06-18",
                    "due_date_only": True,
                    "remote_status": "unknown",
                },
                {
                    "id": "canvas:assignment:999",
                    "title": "Retained Old Lab",
                    "course": "操作系统",
                    "due_ts": "2026-06-05T23:59:00+08:00",
                    "remote_status": "unknown",
                    "retained_after_upstream_drop": True,
                    "missing_streak": 2,
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (u_dir / "haoke_cache.json").write_text(
        json.dumps(
            [
                {
                    "id": 5001,
                    "title": "好课作业1",
                    "course": "计算机网络",
                    "due_ts": "2026-06-16T22:00:00+08:00",
                    "remote_status": "pending",
                },
                {
                    "id": 5002,
                    "title": "好课测验1",
                    "course": "计算机网络",
                    "due_ts": "2026-06-17T18:00:00+08:00",
                    "remote_status": "submitted",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (u_dir / "zhixuemeng_cache.json").write_text(
        json.dumps(
            {
                "user": "2350001",
                "items": [
                    {
                        "id": "zxm_301",
                        "title": "智学盟实验1",
                        "course": "数据库原理",
                        "due_ts": "2026-06-19T20:00:00+08:00",
                        "remote_status": "pending",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (u_dir / "zhihuishu_cache.json").write_text(
        json.dumps(
            {
                "fetched_at": FIXED_NOW.timestamp(),
                "sync_complete": True,
                "items": [
                    {
                        "id": "zhs_701",
                        "title": "线代作业A",
                        "course": "线性代数",
                        "due_ts": "2026-06-20T23:59:00+08:00",
                        "remote_status": "pending",
                    },
                    {
                        "id": "zhs_702",
                        "title": "线代作业B",
                        "course": "线性代数",
                        "due_ts": "2026-06-12T23:59:00+08:00",
                        "remote_status": "submitted",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (u_dir / "ketangpai_cache.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "ktp_hw_801",
                        "title": "课堂派大作业",
                        "course": "软件工程",
                        "due_ts": "2026-06-21T12:00:00+08:00",
                        "remote_status": "pending",
                    },
                    {
                        "id": "ktp_test_802",
                        "title": "课堂派随堂测",
                        "course": "软件工程",
                        "due_ts": "2026-06-14T15:30:00+08:00",
                        "remote_status": "submitted",
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (u_dir / "tongjioj_cache.json").write_text(
        json.dumps(
            {
                "version": 3,
                "sync_complete": True,
                "items": [
                    {
                        "id": "tjoj_3815",
                        "assignment_id": "3815",
                        "title": "Homework 1",
                        "course": "数据结构",
                        "due_ts": "2026-06-22T23:59:59+08:00",
                        "remote_status": "unknown",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Mocked upstream HTTP sessions for all 6 platforms
    canvas_ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "BEGIN:VEVENT",
            "UID:event-assignment-101",
            "SUMMARY:Canvas Lab 1",
            "DESCRIPTION:课程: 操作系统",
            "URL:https://canvas.tongji.edu.cn/courses/1/assignments/101",
            "DTSTART:20260615T155900Z",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:event-assignment-102",
            "SUMMARY:Canvas Reading",
            "DESCRIPTION:课程: 操作系统",
            "URL:https://canvas.tongji.edu.cn/courses/1/assignments/102",
            "DTSTART;VALUE=DATE:20260618",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )

    aes_key_b64 = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")

    def haoke_handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if url.endswith("/api/auth/getRsaKey"):
            return _FakeResponse(json_data={"code": 200, "data": {"keyId": "k1", "key": aes_key_b64}})
        if url.endswith("/api/auth/userNoLogin"):
            return _FakeResponse(json_data={"code": 200, "data": {"token": "hk-live-token"}})
        if url.endswith("/api/teach/instance/listMyClass"):
            return _FakeResponse(
                json_data={
                    "code": 200,
                    "data": {
                        "teachClassResponseList": [
                            {"classId": "cls1", "instanceId": "inst1", "instanceName": "计算机网络"}
                        ]
                    },
                }
            )
        if url.endswith("/api/learn/task/listTask"):
            return _FakeResponse(
                json_data={
                    "code": 200,
                    "data": {
                        "rowList": [
                            {
                                "taskId": 5001,
                                "taskName": "好课作业1",
                                "endTime": "2026-06-16 22:00:00",
                                "submitStatus": 0,
                            }
                        ],
                        "pages": 1,
                    },
                }
            )
        if url.endswith("/api/learn/task/listEasyTask"):
            return _FakeResponse(json_data={"code": 200, "data": {"rowList": [], "pages": 1}})
        if url.endswith("/api/learn/task/listUnitTask"):
            return _FakeResponse(
                json_data={
                    "code": 200,
                    "data": {
                        "chapterList": [
                            {
                                "lectureList": [
                                    {
                                        "taskList": [
                                            {
                                                "taskId": 5002,
                                                "taskName": "好课测验1",
                                                "endTime": "2026-06-17 18:00:00",
                                                "submitStatus": 1,
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    },
                }
            )
        raise AssertionError(f"Unexpected Haoke URL: {url}")

    def zxm_handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if url.endswith("/edu/eduCourseUser/list"):
            return _FakeResponse(
                json_data={
                    "success": True,
                    "result": {
                        "records": [
                            {"courseCode": "DB101", "courseName": "数据库原理", "semester_dictText": "2025-2026第二学期"}
                        ],
                        "pages": 1,
                    },
                }
            )
        if url.endswith("/edu/eduCourseWork/todoList"):
            return _FakeResponse(
                json_data={
                    "success": True,
                    "result": {
                        "records": [
                            {
                                "id": "301",
                                "title": "智学盟实验1",
                                "courseName": "数据库原理",
                                "endTime": "2026-06-19 20:00:00",
                                "submitStatus": 0,
                            }
                        ],
                        "pages": 1,
                    },
                }
            )
        raise AssertionError(f"Unexpected Zhixuemeng URL: {url}")

    def zhs_handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        params = kwargs.get("params") or {}
        if params.get("status") == 0:
            return _FakeResponse(
                json_data={
                    "code": 200,
                    "pages": 1,
                    "data": [
                        {
                            "taskId": "701",
                            "title": "线代作业A",
                            "endTime": "2026-06-20 23:59:00",
                        }
                    ],
                }
            )
        if params.get("status") == 1:
            return _FakeResponse(
                json_data={
                    "code": 200,
                    "pages": 1,
                    "data": [
                        {
                            "taskId": "702",
                            "title": "线代作业B",
                            "endTime": "2026-06-12 23:59:00",
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected Zhihuishu params: {params}")

    def ktp_handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if url.endswith("/courseApi/simpleLists"):
            return _FakeResponse(
                json_data={
                    "status": 1,
                    "data": {
                        "toplists": [],
                        "lists": [
                            {"id": "c_se", "coursename": "软件工程", "fixTerm": "2025-2026-2", "classending": "0"}
                        ],
                    },
                }
            )
        if url.endswith("/FutureV2/CourseMeans/getCourseContent"):
            body = kwargs.get("json") or {}
            if body.get("contenttype") == 4:
                return _FakeResponse(
                    json_data={
                        "status": 1,
                        "data": {
                            "pageTotal": 1,
                            "lists": [
                                {
                                    "id": "801",
                                    "title": "课堂派大作业",
                                    "endtime": "2026-06-21 12:00:00",
                                    "mstatus": 0,
                                }
                            ],
                        },
                    }
                )
            if body.get("contenttype") == 6:
                return _FakeResponse(
                    json_data={
                        "status": 1,
                        "data": {
                            "pageTotal": 1,
                            "lists": [
                                {
                                    "id": "802",
                                    "title": "课堂派随堂测",
                                    "endtime": "2026-06-14 15:30:00",
                                    "submit_state": 1,
                                }
                            ],
                        },
                    }
                )
        raise AssertionError(f"Unexpected Ketangpai URL: {url}")

    oj_html = """<!DOCTYPE html>
<html><head><title>Assignments</title></head><body>
<h2 id="course_btn" data-id="42"><a href="#">42: 数据结构</a></h2>
<div id="course42">
<table class="sharif_table">
<thead><tr><th>Name</th><th>Plan</th><th>Problems</th><th>Sub</th><th>Coef</th><th>Start</th><th>Finish</th><th>Status</th></tr></thead>
<tr>
  <td>Homework 1</td>
  <td>Plan A</td>
  <td><a href="https://oj.tongji.edu.cn/index.php/assignments/problems_list/3815">3 problems</a></td>
  <td>1</td>
  <td>100%</td>
  <td>2026-06-01 00:00:00</td>
  <td>2026-06-22 23:59:59</td>
  <td>Open</td>
</tr>
</table>
</div>
</body></html>"""

    sessions = {
        "canvas": _FakeSession(lambda m, u, kw: _FakeResponse(text=canvas_ics, headers={"Content-Type": "text/calendar"})),
        "haoke": _FakeSession(haoke_handler),
        "zhixuemeng": _FakeSession(zxm_handler),
        "zhihuishu": _FakeSession(zhs_handler),
        "ketangpai": _FakeSession(ktp_handler),
        "tongjioj": _FakeSession(lambda m, u, kw: _FakeResponse(text=oj_html, headers={"Content-Type": "text/html"})),
    }
    return data_dir, sessions, secrets_used


def test_live_reconciliation_all_six_platforms_consistent_and_zero_disk_writes(tmp_path):
    data_dir, sessions, secrets_used = _seed_full_six_platform_user(tmp_path)
    before_snap = _snapshot_tree(data_dir)

    report = recon.reconcile_user(
        data_dir,
        "alice",
        mode="live",
        sessions=sessions,
        now=FIXED_NOW,
    )

    after_snap = _snapshot_tree(data_dir)
    assert after_snap == before_snap, "Read-only live reconciliation MUST NOT create or modify any file in data_dir"

    assert report["ok"] is True
    assert report["summary"] == {"total": 6, "ok": 6, "discrepancies": 0, "errors": 0, "skipped": 0}

    for platform in recon.PLATFORMS:
        entry = report["platforms"][platform]
        assert entry["status"] == "ok", f"{platform}: {entry}"
        assert entry["diff"]["is_consistent"] is True

    # Canvas retained item is reported distinctly from extra_in_system and does not cause discrepancy.
    canvas_diff = report["platforms"]["canvas"]["diff"]
    assert canvas_diff["counts"]["upstream"] == 2
    assert canvas_diff["counts"]["system_total"] == 3
    assert canvas_diff["counts"]["system_active"] == 2
    assert canvas_diff["counts"]["system_retained"] == 1
    assert canvas_diff["counts"]["extra_in_system"] == 0
    assert [item["id"] for item in canvas_diff["retained_in_system"]] == ["canvas:assignment:999"]

    # Zhihuishu live API uses the exact real taskList endpoint and Referer host.
    zhs_calls = sessions["zhihuishu"].calls
    assert len(zhs_calls) == 2
    assert all(call["url"] == "https://kg-run-student.zhihuishu.com/student/gateway/t/task/taskList" for call in zhs_calls)
    assert sessions["zhihuishu"].headers.get("Referer") == "https://ai-smart-course-student-pro.zhihuishu.com/"

    # Tongji OJ strictly issued 1 GET to /index.php/assignments only (allow_redirects=False) and never touched problem pages.
    oj_calls = sessions["tongjioj"].calls
    assert len(oj_calls) == 1
    assert oj_calls[0]["method"] == "GET"
    assert oj_calls[0]["url"] == recon.TONGJIOJ_ASSIGNMENTS_URL
    assert oj_calls[0]["kwargs"].get("allow_redirects") is False

    # No secret ever leaks into serialized JSON or human output.
    serialized = json.dumps(report, ensure_ascii=False) + "\n" + recon.format_human_report(report)
    for secret_val in secrets_used.values():
        assert secret_val not in serialized


def test_reconcile_items_detects_all_four_dimensions_and_canvas_aliases():
    upstream = [
        {"id": "101", "title": "Due Shifted", "due_ts": "2026-06-15T23:59:00+08:00", "remote_status": "pending"},
        {"id": "102", "title": "Status Changed", "due_ts": "2026-06-16T12:00:00+08:00", "remote_status": "submitted"},
        {"id": "103", "title": "Missing In Cache", "due_ts": "2026-06-17T12:00:00+08:00", "remote_status": "pending"},
        {"id": "104", "title": "UTC Equivalent", "due_ts": "2026-06-18T10:00:00+08:00", "remote_status": "pending"},
    ]
    system = [
        {"id": "101", "title": "Due Shifted", "due_ts": "2026-06-15T20:00:00+08:00", "remote_status": "pending"},
        {"id": "102", "title": "Status Changed", "due_ts": "2026-06-16T12:00:00+08:00", "remote_status": "pending"},
        {"id": "104", "title": "UTC Equivalent", "due_ts": "2026-06-18T02:00:00Z", "remote_status": "pending"},
        {"id": "105", "title": "Unexpected Extra", "due_ts": "2026-06-19T12:00:00+08:00", "remote_status": "pending"},
        {
            "id": "106",
            "title": "Retained Unfinished",
            "due_ts": "2026-06-02T12:00:00+08:00",
            "remote_status": "pending",
            "retained_after_upstream_drop": True,
            "missing_streak": 3,
        },
    ]

    diff = recon.reconcile_items("haoke", upstream, system)
    # JSON serialization MUST succeed without TypeError on date/datetime values.
    roundtripped = json.loads(json.dumps(diff, ensure_ascii=False))
    assert roundtripped["is_consistent"] is False
    assert diff["counts"]["upstream"] == 4
    assert diff["counts"]["system_total"] == 5
    assert diff["counts"]["system_active"] == 4
    assert diff["counts"]["system_retained"] == 1
    assert diff["counts"]["matched"] == 3
    assert [x["id"] for x in diff["missing_in_system"]] == ["103"]
    assert [x["id"] for x in diff["extra_in_system"]] == ["105"]
    assert [x["id"] for x in diff["retained_in_system"]] == ["106"]
    assert [x["id"] for x in diff["due_mismatches"]] == ["101"]
    assert diff["due_mismatches"][0]["upstream_kind"] == "exact_dt"
    assert diff["due_mismatches"][0]["system_kind"] == "exact_dt"
    assert diff["due_mismatches"][0]["upstream_due"] == "2026-06-15T23:59:00+08:00"
    assert diff["due_mismatches"][0]["system_due"] == "2026-06-15T20:00:00+08:00"
    assert [x["id"] for x in diff["status_mismatches"]] == ["102"]

    # Date-only mismatch also serializes cleanly as ISO date strings.
    date_only_diff = recon.reconcile_items(
        "canvas",
        [{"id": "canvas:assignment:7", "title": "Read", "due_ts": "2026-06-18", "due_date_only": True, "remote_status": "unknown"}],
        [{"id": "canvas:assignment:7", "title": "Read", "due_ts": "2026-06-19", "due_date_only": True, "remote_status": "unknown"}],
    )
    date_only_json = json.loads(json.dumps(date_only_diff, ensure_ascii=False))
    assert date_only_json["is_consistent"] is False
    assert date_only_json["due_mismatches"][0]["upstream_kind"] == "date_only"
    assert date_only_json["due_mismatches"][0]["upstream_due"] == "2026-06-18"
    assert date_only_json["due_mismatches"][0]["system_due"] == "2026-06-19"

    # Canvas migration alias maps legacy ID to canonical ID cleanly.
    alias_diff = recon.reconcile_items(
        "canvas",
        [{"id": "canvas:assignment:42", "title": "Lab", "due_ts": "2026-06-15", "due_date_only": True, "remote_status": "unknown"}],
        [{"id": "legacy_42", "title": "Lab", "due_ts": "2026-06-15", "due_date_only": True, "remote_status": "unknown"}],
        canvas_aliases={"legacy_42": "canvas:assignment:42"},
    )
    assert alias_diff["is_consistent"] is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://oj.tongji.edu.cn/index.php/assignments/problems_list/3815",
        "https://oj.tongji.edu.cn/index.php/problems/123",
        "https://oj.tongji.edu.cn/index.php/submit",
        "https://oj.tongji.edu.cn/index.php/login",
        "https://oj.tongji.edu.cn/index.php/dashboard",
        "https://oj.tongji.edu.cn/index.php/assignments?course=1",
        "https://oj.tongji.edu.cn/index.php/assignments#section",
        "file:///etc/passwd",
        "",
    ],
)
def test_tongji_oj_readonly_url_boundary_rejects_non_list_urls(tmp_path, bad_url):
    with pytest.raises(recon.TongjiOJBoundaryError):
        recon.assert_tongji_oj_readonly_url(bad_url)

    called = False

    def fail_if_called(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        nonlocal called
        called = True
        return _FakeResponse(status_code=200, text="")

    sess = _FakeSession(fail_if_called)
    with pytest.raises(recon.TongjiOJBoundaryError):
        recon.fetch_tongjioj_readonly(
            tmp_path,
            config={"tongjioj_cookies_encrypted": "unused"},
            master_key=None,
            account_id=None,
            timeout=5.0,
            session=sess,
            target_url=bad_url,
        )
    assert called is False


def test_tongji_oj_enforces_unknown_remote_status_invariant(tmp_path):
    diff = recon.reconcile_items(
        "tongjioj",
        [{"id": "tjoj_1", "title": "HW1", "due_ts": "2026-06-20T23:59:59+08:00", "remote_status": "unknown"}],
        [{"id": "tjoj_1", "title": "HW1", "due_ts": "2026-06-20T23:59:59+08:00", "remote_status": "submitted"}],
    )
    assert diff["is_consistent"] is False
    assert any(v["code"] == "tongjioj_remote_status_must_be_unknown" and v["side"] == "system" for v in diff["policy_violations"])


@pytest.mark.parametrize("problem", ["missing_credentials", "cache_missing", "pending_wal", "bad_status"])
def test_missing_evidence_cannot_pass_reconciliation(tmp_path, problem):
    folder = tmp_path / "users" / "alice"
    folder.mkdir(parents=True)
    (folder / "config.json").write_text('{"calendar_feed_url":"test"}', encoding="utf-8")
    if problem != "cache_missing":
        (folder / "canvas_cache.json").write_text("[]", encoding="utf-8")
    if problem == "pending_wal":
        (folder / ".tx_wal.json").write_text("{}", encoding="utf-8")
    if problem == "bad_status":
        (folder / "platform_sync_status.json").write_text("[]", encoding="utf-8")
    def fetch(*args, **kwargs):
        if problem == "missing_credentials":
            return recon.UpstreamFetchResult(False, "missing_credentials")
        return recon.UpstreamFetchResult(True, "ok", items=[])
    before = _snapshot_tree(tmp_path)
    for mode in (["live"] if problem == "missing_credentials" else ["live", "cache-check"]):
        result = recon.reconcile_user(tmp_path, "alice", mode=mode, platforms=["canvas"], fetchers={"canvas": fetch})
        assert result["ok"] is False
        assert result["summary"]["ok"] == 0
        assert before == _snapshot_tree(tmp_path)


def test_error_diagnostics_and_zero_writes_without_encryption_key(tmp_path):
    data_dir = tmp_path / "data"
    u_dir = data_dir / "users" / "bob"
    u_dir.mkdir(parents=True)
    secret_feed = "https://canvas.tongji.edu.cn/feeds/calendars/user_SECRET_LEAK_GUARD.ics"
    (u_dir / "config.json").write_text(
        json.dumps(
            {
                "calendar_feed_url": secret_feed,
                "haoke_username": "u1",
                "haoke_password_encrypted": "enc-without-key",
            }
        ),
        encoding="utf-8",
    )
    (u_dir / "canvas_cache.json").write_text("[]", encoding="utf-8")

    # No .encryption_key present: must NOT create it!
    before_snap = _snapshot_tree(data_dir)

    def raise_net_with_url(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        raise requests.ConnectionError(f"failed to connect to {url}")

    report = recon.reconcile_user(
        data_dir,
        "bob",
        platforms=["canvas", "haoke", "tongjioj"],
        mode="live",
        sessions={"canvas": _FakeSession(raise_net_with_url)},
        now=FIXED_NOW,
    )
    after_snap = _snapshot_tree(data_dir)
    assert after_snap == before_snap
    assert not (data_dir / ".encryption_key").exists()

    assert report["ok"] is False
    assert report["platforms"]["canvas"]["status"] == "network_unavailable"
    assert report["platforms"]["haoke"]["status"] == "missing_credentials"
    assert report["platforms"]["tongjioj"]["status"] == "missing_credentials"
    # Secret feed URL inside requests exception MUST NOT leak into output.
    serialized = json.dumps(report, ensure_ascii=False)
    assert secret_feed not in serialized
    assert "SECRET_LEAK_GUARD" not in serialized


def test_auth_expired_and_schema_anomaly_diagnostics(tmp_path):
    data_dir, sessions, _ = _seed_full_six_platform_user(tmp_path)
    sessions["canvas"] = _FakeSession(lambda m, u, kw: _FakeResponse(status_code=401, text="Unauthorized"))
    sessions["tongjioj"] = _FakeSession(lambda m, u, kw: _FakeResponse(status_code=302, text=""))
    sessions["zhixuemeng"] = _FakeSession(
        lambda m, u, kw: _FakeResponse(
            status_code=200,
            text="<html><head><title>统一身份认证登录</title></head><body><form action='/login'><input type='password'></form></body></html>",
            headers={"Content-Type": "text/html"},
        )
    )

    before_snap = _snapshot_tree(data_dir)
    report = recon.reconcile_user(
        data_dir,
        "alice",
        platforms=["canvas", "tongjioj", "zhixuemeng"],
        mode="live",
        sessions=sessions,
        now=FIXED_NOW,
    )
    assert _snapshot_tree(data_dir) == before_snap
    assert report["ok"] is False
    assert report["platforms"]["canvas"]["status"] == "auth_expired"
    assert report["platforms"]["tongjioj"]["status"] == "auth_expired"
    assert report["platforms"]["zhixuemeng"]["status"] == "schema_anomaly"


def test_cache_check_cli_subprocess_zero_writes_and_exit_codes(tmp_path):
    data_dir, _, secrets_used = _seed_full_six_platform_user(tmp_path)
    before_snap = _snapshot_tree(data_dir)

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "reconcile_platforms_readonly.py"),
            "--data-dir",
            str(data_dir),
            "--user",
            "alice",
            "--mode",
            "cache-check",
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    assert _snapshot_tree(data_dir) == before_snap

    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["platforms"]["canvas"]["cache"]["retained_after_upstream_drop"] == 1
    assert payload["platforms"]["tongjioj"]["cache"]["schema_ok"] is True
    for secret_val in secrets_used.values():
        assert secret_val not in proc.stdout

    # Corrupt cache triggers fail-closed exit code 2 without modifying disk.
    (data_dir / "users" / "alice" / "haoke_cache.json").write_text("{corrupt", encoding="utf-8")
    corrupt_snap = _snapshot_tree(data_dir)
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "reconcile_platforms_readonly.py"),
            "--data-dir",
            str(data_dir),
            "--user",
            "alice",
            "--platforms",
            "haoke",
            "--mode",
            "cache-check",
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc_bad.returncode == 2
    assert _snapshot_tree(data_dir) == corrupt_snap
    bad_payload = json.loads(proc_bad.stdout)
    assert bad_payload["ok"] is False
    assert bad_payload["platforms"]["haoke"]["status"] == "corrupt_json"

    # Nonexistent user returns exit code 1 without creating user directory.
    proc_missing = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "reconcile_platforms_readonly.py"),
            "--data-dir",
            str(data_dir),
            "--user",
            "nobody_here",
            "--mode",
            "cache-check",
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc_missing.returncode == 1
    assert not (data_dir / "users" / "nobody_here").exists()


def test_tongji_oj_readonly_session_applies_validated_vpn_proxy(monkeypatch):
    monkeypatch.setattr(recon.settings, "TONGJIOJ_VPN_PROXY_URL", "http://127.0.0.1:18080")
    sess = recon._make_oj_readonly_session()
    try:
        assert sess.trust_env is False
        assert sess.proxies.get("http") == "http://127.0.0.1:18080"
        assert sess.proxies.get("https") == "http://127.0.0.1:18080"
    finally:
        sess.close()

    monkeypatch.setattr(recon.settings, "TONGJIOJ_VPN_PROXY_URL", "http://evil.example.com:8080")
    with pytest.raises(ValueError, match="Invalid OJ VPN proxy"):
        recon._make_oj_readonly_session()


def test_recommend_tests_covers_new_reliability_modules():
    catalog = recommend_tests.build_catalog(ROOT)

    tx_rec = recommend_tests.classify("tx_wal.py", catalog, ROOT)
    assert tx_rec.suite == "acceptance"
    assert "tests/test_r2_wal_core.py" in tx_rec.tests
    assert "tests/test_r5_wal_fault_matrix.py" in tx_rec.tests

    cred_rec = recommend_tests.classify("sync_credibility.py", catalog, ROOT)
    assert "tests/test_r3_credibility_core.py" in cred_rec.tests
    assert "tests/test_r4_backend_credibility.py" in cred_rec.tests

    boot_rec = recommend_tests.classify("routes/bootstrap.py", catalog, ROOT)
    assert boot_rec.suite == "acceptance"
    assert "tests/test_bootstrap_api.py" in boot_rec.tests
    assert "tests/test_r4_backend_credibility.py" in boot_rec.tests

    script_rec = recommend_tests.classify("scripts/reconcile_platforms_readonly.py", catalog, ROOT)
    assert script_rec.suite == "scripts"
    assert "tests/test_r5_readonly_reconciliation.py" in script_rec.tests
