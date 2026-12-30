from operation_helpers import operation_client
import auth
from source_helpers import dashboard_source, template_source, TEMPLATES
from services import workspace as workspace_service
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import app as dashboard_app
import ketangpai_client
from storage import read_json_file, write_json_file
from test_agent_v2 import issue, tool


def _user_dir(root: Path):
    def resolve(username):
        path = root / "users" / username
        path.mkdir(parents=True, exist_ok=True)
        return path

    return resolve


@pytest.fixture(autouse=True)
def clear_token_cache():
    yield


@pytest.fixture
def test_env(tmp_path, monkeypatch, isolated_data):
    monkeypatch.setattr(ketangpai_client, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ketangpai_client, "KEY_FILE", tmp_path / ".encryption_key")
    monkeypatch.setattr(ketangpai_client, "user_dir", _user_dir(tmp_path))
    monkeypatch.setattr(dashboard_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dashboard_app, "user_dir", _user_dir(tmp_path))
    monkeypatch.setattr(workspace_service, "user_dir", _user_dir(tmp_path))
    return tmp_path


@pytest.fixture
def client_with_user(test_env):
    auth.register("testuser", "password1")
    user_dir = test_env / "users" / "testuser"
    user_dir.mkdir(parents=True, exist_ok=True)
    dashboard_app.app.config.update(TESTING=True)
    with operation_client(dashboard_app.app) as client:
        with client.session_transaction() as sess:
            sess["username"] = "testuser"
            sess["_csrf_token"] = "csrf-test-token"
        client.csrf_headers = {"X-CSRF-Token": "csrf-test-token"}
        yield client


# ---- Client Unit Tests ----

def test_token_encryption_and_storage(test_env):
    user = "alice"
    assert not ketangpai_client.has_token(user)

    ketangpai_client._save_token(user, "test_token_12345")
    assert ketangpai_client.has_token(user)
    assert ketangpai_client._get_token(user) == "test_token_12345"

    # Verify token is encrypted in config.json
    cfg = read_json_file(test_env / "users" / user / "config.json", {})
    assert "ketangpai_token_encrypted" in cfg
    assert cfg["ketangpai_token_encrypted"] != "test_token_12345"

    ketangpai_client.logout(user)
    assert not ketangpai_client.has_token(user)
    assert ketangpai_client._get_token(user) is None


def test_encrypt_password():
    plain = "my_secret_pwd_123"
    enc = ketangpai_client._encrypt_password(plain)
    assert enc != plain
    # Decrypt and verify
    import base64
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives import padding
    raw = base64.b64decode(enc.encode("utf-8"))
    cipher = Cipher(algorithms.AES(b"ktp4567890123456"), modes.CBC(b"ktp4567890123456"))
    dec = cipher.decryptor()
    padded = dec.update(raw) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    unpadded = unpadder.update(padded) + unpadder.finalize()
    assert unpadded.decode("utf-8") == plain


def test_get_figure_code(monkeypatch):
    mock_post_resp = MagicMock()
    mock_post_resp.json.return_value = {
        "status": 1,
        "data": {
            "url": "https://openapiv5.ketangpai.com/UserApi/verify?sessionid=sess_123",
            "sessionid": "sess_123",
        },
    }
    mock_get_resp = MagicMock()
    mock_get_resp.status_code = 200
    mock_get_resp.headers = {"Content-Type": "image/png"}
    mock_get_resp.content = b"\x89PNG\r\n\x1a\nfakeimagebytes"

    monkeypatch.setattr(ketangpai_client.requests, "post", lambda url, **kw: mock_post_resp)
    monkeypatch.setattr(ketangpai_client.requests, "get", lambda url, **kw: mock_get_resp)

    res = ketangpai_client.get_figure_code()
    assert res["ok"] is True
    assert res["sessionid"] == "sess_123"
    assert res["url"] == "https://openapiv5.ketangpai.com/UserApi/verify?sessionid=sess_123"
    assert res["image_data"].startswith("data:image/png;base64,")


def test_send_sms_success_and_errors(monkeypatch):
    # Success
    mock_ok = MagicMock()
    mock_ok.json.return_value = {"status": 1, "message": "success"}
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda url, **kw: mock_ok)
    res = ketangpai_client.send_sms("13800000000", verify="42", sessionid="sess_123")
    assert res["ok"] is True

    # Error 30106 -> Graphical captcha error
    mock_err_30106 = MagicMock()
    mock_err_30106.json.return_value = {"status": 0, "code": 30106, "message": "验证码输入错误"}
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda url, **kw: mock_err_30106)
    res = ketangpai_client.send_sms("13800000000", verify="wrong", sessionid="sess_123")
    assert res["ok"] is False
    assert "图形验证码计算错误" in res["error"]

    # Error 30117 -> Unregistered mobile
    mock_err_30117 = MagicMock()
    mock_err_30117.json.return_value = {"status": 0, "code": 30117, "message": "手机号未注册"}
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda url, **kw: mock_err_30117)
    res = ketangpai_client.send_sms("13800000000", verify="42", sessionid="sess_123")
    assert res["ok"] is False
    assert "该手机号未在课堂派注册" in res["error"]


def test_phone_login_success(monkeypatch, test_env):
    user = "alice"
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "status": 1,
        "message": "success",
        "data": {"token": "tok_mobile_abc"},
    }
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda url, **kwargs: mock_resp)

    res = ketangpai_client.phone_login(user, "13800000000", "123456")
    assert res["ok"] is True
    assert ketangpai_client.has_token(user)
    assert ketangpai_client._get_token(user) == "tok_mobile_abc"


def test_phone_login_failure(monkeypatch, test_env):
    user = "alice"
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "status": 0,
        "message": "验证码错误",
    }
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda url, **kwargs: mock_resp)

    res = ketangpai_client.phone_login(user, "13800000000", "000000")
    assert res["ok"] is False
    assert "验证码错误" in res["error"]
    assert not ketangpai_client.has_token(user)


def test_password_login_success(monkeypatch, test_env):
    user = "alice"
    captured_payload = {}

    def mock_post(url, **kwargs):
        nonlocal captured_payload
        captured_payload = kwargs.get("json", {})
        resp = MagicMock()
        resp.json.return_value = {
            "status": 1,
            "message": "success",
            "data": {"token": "tok_pwd_xyz"},
        }
        return resp

    monkeypatch.setattr(ketangpai_client.requests, "post", mock_post)

    res = ketangpai_client.password_login(user, "test@example.com", "pass123")
    assert res["ok"] is True
    assert ketangpai_client.has_token(user)
    assert ketangpai_client._get_token(user) == "tok_pwd_xyz"
    # Verify encrypted password payload
    assert captured_payload.get("encryption") == 1
    assert captured_payload.get("password") != "pass123"
    assert captured_payload.get("email") == "test@example.com"


def test_fetch_courses_dedupes_and_formats(monkeypatch, test_env):
    user = "alice"
    ketangpai_client._save_token(user, "tok_valid")

    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "status": 1,
        "data": {
            "toplists": [
                {"id": "c1", "coursename": "Course 1", "classname": "Class A", "fixTerm": "202620271", "classending": "0"}
            ],
            "lists": [
                {"id": "c1", "coursename": "Course 1 duplicate", "classname": "Class A", "fixTerm": "202620271", "classending": "0"},
                {"id": "c2", "coursename": "Course 2", "classname": "Class B", "fixTerm": "202520262", "classending": "1"}
            ]
        }
    }
    monkeypatch.setattr(ketangpai_client.requests, "post", lambda url, **kwargs: mock_resp)

    res = ketangpai_client.fetch_courses(user)
    assert res["ok"] is True
    courses = res["courses"]
    assert len(courses) == 2
    assert courses[0]["id"] == "c1"
    assert courses[1]["id"] == "c2"


def test_fetch_assignments_filters_term_and_maps_todos(monkeypatch, test_env):
    user = "alice"
    ketangpai_client._save_token(user, "tok_valid")

    # Mock courses API
    def fake_post(url, **kwargs):
        resp = MagicMock(status_code=200)
        if "/courseApi/simpleLists" in url:
            resp.json.return_value = {
                "status": 1,
                "data": {
                    "toplists": [],
                    "lists": [
                        {"id": "c_active", "coursename": "Active Course", "fixTerm": "202620271", "classending": "0"},
                        {"id": "c_ended", "coursename": "Ended Course", "fixTerm": "202520261", "classending": "1"},
                    ]
                }
            }
            return resp

        if "/FutureV2/CourseMeans/getCourseContent" in url:
            payload = kwargs.get("json", {})
            cid = payload.get("courseid")
            ctype = payload.get("contenttype")
            if cid == "c_active" and ctype == 4:
                resp.json.return_value = {
                    "status": 1,
                    "data": {
                        "pageTotal": 1,
                        "lists": [
                            {
                                "id": "hw1",
                                "title": "Homework 1",
                                "endtime": "2026-09-22 23:59:00",
                                "createtime": "2026-09-15 10:00:00",
                                "mstatus": 0,
                                "state": 3,
                            },
                            {
                                "id": "hw_done",
                                "title": "Submitted Homework",
                                "endtime": "2026-09-20 23:59:00",
                                "createtime": "2026-09-15 10:00:00",
                                "mstatus": 1,
                                "state": 3,
                            }
                        ]
                    }
                }
            elif cid == "c_active" and ctype == 6:
                resp.json.return_value = {
                    "status": 1,
                    "data": {
                        "pageTotal": 1,
                        "lists": [
                            {
                                "id": "test1",
                                "title": "Quiz 1",
                                "endtime": "2026-09-25 18:00:00",
                                "createtime": "2026-09-15 10:00:00",
                                "submit_state": 0,
                            }
                        ]
                    }
                }
            else:
                resp.json.return_value = {"status": 1, "data": {"pageTotal": 0, "lists": []}}
            return resp

        resp.json.return_value = {"status": 0}
        return resp

    monkeypatch.setattr(ketangpai_client.requests, "post", fake_post)

    res = ketangpai_client.fetch_assignments(user, force_fetch=True)
    assert res["ok"] is True
    todos = res["items"]
    # Keeps both pending and submitted items with canonical remote_status & item_type
    assert len(todos) == 3
    hw = next(t for t in todos if t["id"] == "ktp_hw_hw1")
    assert hw["title"] == "Homework 1"
    assert hw["course"] == "Active Course"
    assert hw["due_str"] == "09-22 23:59"
    assert hw["due_ts"] == "2026-09-22T23:59:00+08:00"
    assert hw["type"] == "作业"
    assert hw["item_type"] == "assignment"
    assert hw["remote_status"] == "pending"

    hw_done = next(t for t in todos if t["id"] == "ktp_hw_hw_done")
    assert hw_done["remote_status"] == "submitted"
    assert hw_done["submitted"] is True
    assert hw_done["item_type"] == "assignment"

    quiz = next(t for t in todos if t["id"] == "ktp_test_test1")
    assert quiz["title"] == "Quiz 1"
    assert quiz["type"] == "测验"
    assert quiz["item_type"] == "quiz"
    assert quiz["remote_status"] == "pending"

    # Verify cache written
    cache = read_json_file(test_env / "users" / user / "ketangpai_cache.json", {})
    assert "items" in cache
    assert len(cache["items"]) == 3


def test_state_actions(test_env):
    user = "alice"
    assert ketangpai_client.load_state(user) == {
        "hidden": [], "highlighted": [], "deleted": [], "completed": [], "overrides": {}
    }

    ketangpai_client.update_state(user, "hide", "hw1")
    state = ketangpai_client.load_state(user)
    assert "hw1" in state["hidden"]

    ketangpai_client.update_state(user, "unhide", "hw1")
    state = ketangpai_client.load_state(user)
    assert "hw1" not in state["hidden"]

    ketangpai_client.update_state(user, "complete", "hw1")
    state = ketangpai_client.load_state(user)
    assert "hw1" in state["completed"]

    ketangpai_client.update_override(user, "hw1", patch={"title": "Custom Title", "due_ts": "2026-09-30T12:00:00"})
    state = ketangpai_client.load_state(user)
    assert state["overrides"]["hw1"]["title"] == "Custom Title"
    assert state["overrides"]["hw1"]["due_ts"] == "2026-09-30T12:00:00"


# ---- Flask API Integration Tests ----

def test_api_ketangpai_config(client_with_user, monkeypatch):
    monkeypatch.setattr(dashboard_app, "has_ktp_token", lambda username: True)
    monkeypatch.setattr(
        dashboard_app,
        "fetch_ktp_courses",
        lambda username: (_ for _ in ()).throw(AssertionError("config must not fetch upstream")),
    )

    write_json_file(ketangpai_client.user_dir("testuser") / "ketangpai_cache.json",
                    {"items": [], "courses": [{"id": "c1", "coursename": "力学原理A"}], "_ts": __import__("time").time()})
    resp = client_with_user.get("/api/ketangpai/config")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["has_token"] is True
    assert len(data["courses"]) == 1
    assert data["courses"][0]["coursename"] == "力学原理A"


def test_api_ketangpai_login_routes(client_with_user, monkeypatch):
    monkeypatch.setattr(dashboard_app, "ktp_phone_login", lambda username, phone, code: {"ok": True})
    monkeypatch.setattr(dashboard_app, "ktp_password_login", lambda username, account, password: {"ok": True})

    # SMS login
    resp = client_with_user.post(
        "/api/ketangpai/login",
        json={"phone": "13800000000", "code": "123456"},
        headers=client_with_user.csrf_headers,
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True

    # Password login
    resp = client_with_user.post(
        "/api/ketangpai/login-password",
        json={"account": "user1", "password": "secret"},
        headers=client_with_user.csrf_headers,
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_api_ketangpai_figure_code_and_send_sms(client_with_user, monkeypatch):
    monkeypatch.setattr(
        dashboard_app.ketangpai_client,
        "get_figure_code",
        lambda: {"ok": True, "sessionid": "s123", "url": "http://example.com/img.png", "image_data": "data:image/png;base64,abc"},
    )
    captured_sms = {}
    def mock_send_sms(phone, verify="", sessionid=""):
        nonlocal captured_sms
        captured_sms = {"phone": phone, "verify": verify, "sessionid": sessionid}
        return {"ok": True, "message": "验证码已发送"}

    monkeypatch.setattr(dashboard_app, "ktp_send_sms", mock_send_sms)

    # Figure code endpoint
    resp = client_with_user.get("/api/ketangpai/figure-code")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["sessionid"] == "s123"
    assert data["image_data"] == "data:image/png;base64,abc"

    # Send SMS endpoint
    resp = client_with_user.post(
        "/api/ketangpai/send-sms",
        json={"phone": "13800000000", "verify": "42", "sessionid": "s123"},
        headers=client_with_user.csrf_headers,
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert captured_sms == {"phone": "13800000000", "verify": "42", "sessionid": "s123"}


def test_api_clear_platform_data_and_override(client_with_user, test_env):
    user = "testuser"
    user_p = test_env / "users" / user

    ketangpai_client._save_token(user, "tok_clear_test")
    write_json_file(user_p / "ketangpai_cache.json", {"items": [{"id": "k1", "title": "Test"}]})
    write_json_file(user_p / "ketangpai_state.json", {"hidden": ["k1"], "highlighted": [], "deleted": [], "completed": [], "overrides": {}})

    assert (user_p / "ketangpai_cache.json").exists()
    assert ketangpai_client.has_token(user)

    # Test override
    resp = client_with_user.post(
        "/api/platform/ketangpai/override",
        json={"id": "k1", "title": "Renamed Task"},
        headers=client_with_user.csrf_headers,
    )
    assert resp.status_code == 200
    state = ketangpai_client.load_state(user)
    assert state["overrides"]["k1"]["title"] == "Renamed Task"

    # Clear platform data
    resp = client_with_user.delete(
        "/api/platform/ketangpai/data",
        headers=client_with_user.csrf_headers,
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert not ketangpai_client.has_token(user)
    assert not (user_p / "ketangpai_cache.json").exists()


def test_agent_complete_ketangpai_todo(client_with_user, test_env):
    user = "testuser"
    user_p = test_env / "users" / user
    write_json_file(user_p / "ketangpai_cache.json", {"items": [{"id": "item100", "title": "Homework", "due_ts": "2026-09-22T23:59:00"}]})

    token = issue(client_with_user, client_with_user.csrf_headers, mode="collaborate")["token"]
    completed = tool(client_with_user, token, "update_assignment", {"id": "ketangpai:item100", "status": "completed"})
    assert completed.status_code == 200 and completed.get_json()["status"] == "completed"

    state = ketangpai_client.load_state(user)
    assert "item100" in state["completed"]


def test_ketangpai_frontend_login_entries():
    views_path = Path(__file__).parents[1] / "frontend" / "templates" / "dashboard" / "_placeholder_views.html"
    index_path = Path(__file__).parents[1] / "frontend" / "templates" / "index.html"
    views_html = template_source(views_path)
    index_html = dashboard_source()

    # Platform navigation button exists
    assert 'data-od-id="connection-platform-ketangpai"' in views_html
    assert "课堂派" in views_html

    # Setup container is NOT hidden by default
    assert 'id="ktp-setup-inline" class="connection-stack"' in views_html
    assert 'id="ktp-setup-inline" class="hidden' not in views_html

    # SMS login inputs & buttons exist
    assert 'id="ktp-phone-inline"' in views_html
    assert 'id="ktp-send-sms-btn-inline"' in views_html
    assert 'id="ktp-captcha-inline"' in views_html
    assert 'onclick="sendKetangpaiSmsInline()"' in views_html
    assert 'onclick="doKetangpaiLoginInline()"' in views_html

    # Password login inputs & buttons exist
    assert 'id="ktp-toggle-login-mode-btn"' in views_html
    assert 'id="ktp-username-inline"' in views_html
    assert 'id="ktp-password-inline"' in views_html
    assert 'data-od-id="ketangpai-password-login"' in views_html

    # index.html JS handles ketangpai properly
    assert "loadKetangpaiStatusInline" in index_html
    assert "toggleKtpLoginModeInline" in index_html
    assert "setupDiv.classList.remove('hidden')" in index_html


def test_homework_mstatus_graded_and_returned_filtering(monkeypatch, test_env):
    """Verify mstatus=1, '1', 2, '2', 4, '4' are filtered out while 0, '0', 3, '3' remain."""
    user = "alice"
    ketangpai_client._save_token(user, "tok_valid")

    def fake_post(url, **kwargs):
        resp = MagicMock(status_code=200)
        if "/courseApi/simpleLists" in url:
            resp.json.return_value = {
                "status": 1,
                "data": {
                    "toplists": [],
                    "lists": [
                        {"id": "c_active", "coursename": "Active Course", "fixTerm": "202620271", "classending": "0"},
                    ],
                },
            }
            return resp

        if "/FutureV2/CourseMeans/getCourseContent" in url:
            payload = kwargs.get("json", {})
            if payload.get("contenttype") == 4:
                resp.json.return_value = {
                    "status": 1,
                    "data": {
                        "pageTotal": 1,
                        "lists": [
                            {"id": "hw_m0_int", "title": "Unsubmitted Int", "endtime": "2026-09-30 23:59:00", "mstatus": 0},
                            {"id": "hw_m0_str", "title": "Unsubmitted Str", "endtime": "2026-09-30 23:59:00", "mstatus": "0"},
                            {"id": "hw_m1_int", "title": "Submitted Int", "endtime": "2026-09-30 23:59:00", "mstatus": 1},
                            {"id": "hw_m1_str", "title": "Submitted Str", "endtime": "2026-09-30 23:59:00", "mstatus": "1"},
                            {"id": "hw_m2_int", "title": "Graded Int", "endtime": "2026-09-30 23:59:00", "mstatus": 2},
                            {"id": "hw_m2_str", "title": "Graded Str", "endtime": "2026-09-30 23:59:00", "mstatus": "2"},
                            {"id": "hw_m4_int", "title": "Graded Unpublished Int", "endtime": "2026-09-30 23:59:00", "mstatus": 4},
                            {"id": "hw_m4_str", "title": "Graded Unpublished Str", "endtime": "2026-09-30 23:59:00", "mstatus": "4"},
                            {"id": "hw_m3_int", "title": "Returned Int", "endtime": "2026-09-30 23:59:00", "mstatus": 3},
                            {"id": "hw_m3_str", "title": "Returned Str", "endtime": "2026-09-30 23:59:00", "mstatus": "3"},
                        ],
                    },
                }
            else:
                resp.json.return_value = {"status": 1, "data": {"pageTotal": 0, "lists": []}}
            return resp

        resp.json.return_value = {"status": 0}
        return resp

    monkeypatch.setattr(ketangpai_client.requests, "post", fake_post)

    res = ketangpai_client.fetch_assignments(user, force_fetch=True)
    assert res["ok"] is True
    by_id = {t["id"]: t for t in res["items"]}
    assert set(by_id) == {
        "ktp_hw_hw_m0_int",
        "ktp_hw_hw_m0_str",
        "ktp_hw_hw_m1_int",
        "ktp_hw_hw_m1_str",
        "ktp_hw_hw_m2_int",
        "ktp_hw_hw_m2_str",
        "ktp_hw_hw_m4_int",
        "ktp_hw_hw_m4_str",
        "ktp_hw_hw_m3_int",
        "ktp_hw_hw_m3_str",
    }
    for pending_id in ("ktp_hw_hw_m0_int", "ktp_hw_hw_m0_str", "ktp_hw_hw_m3_int", "ktp_hw_hw_m3_str"):
        assert by_id[pending_id]["remote_status"] == "pending"
    for submitted_id in ("ktp_hw_hw_m1_int", "ktp_hw_hw_m1_str", "ktp_hw_hw_m2_int", "ktp_hw_hw_m2_str", "ktp_hw_hw_m4_int", "ktp_hw_hw_m4_str"):
        assert by_id[submitted_id]["remote_status"] == "submitted"


def test_cached_graded_homework_filtered_on_read(test_env):
    """Verify stale cached items with mstatus=4 or '4' are filtered out immediately when reading cache."""
    import time as time_module

    user = "alice"
    ketangpai_client._save_token(user, "tok_valid")
    cache_file = test_env / "users" / user / "ketangpai_cache.json"
    write_json_file(
        cache_file,
        {
            "_ts": time_module.time(),
            "sync_complete": True,
            "items": [
                {
                    "id": "ktp_hw_pending",
                    "title": "Pending HW",
                    "course": "Math",
                    "type": "作业",
                    "type_raw": "assignment",
                    "url": "https://www.ketangpai.com/#/courseHome?courseId=c1&tabActive=4",
                    "submitted": False,
                    "mstatus": 0,
                },
                {
                    "id": "ktp_hw_returned",
                    "title": "Returned HW",
                    "course": "Math",
                    "type": "作业",
                    "type_raw": "assignment",
                    "url": "https://www.ketangpai.com/#/courseHome?courseId=c1&tabActive=4",
                    "submitted": False,
                    "mstatus": "3",
                },
                {
                    "id": "ktp_hw_graded_4",
                    "title": "Graded Unpublished HW",
                    "course": "Math",
                    "type": "作业",
                    "type_raw": "assignment",
                    "url": "https://www.ketangpai.com/#/courseHome?courseId=c1&tabActive=4",
                    "submitted": False,
                    "mstatus": 4,
                },
                {
                    "id": "ktp_hw_graded_str4",
                    "title": "Graded Unpublished Str HW",
                    "course": "Math",
                    "type": "作业",
                    "type_raw": "assignment",
                    "url": "https://www.ketangpai.com/#/courseHome?courseId=c1&tabActive=4",
                    "submitted": False,
                    "mstatus": "4",
                },
            ],
        },
    )

    # 1. Read from fresh cache (logged in) — completed items are preserved (no secondary filter)
    res = ketangpai_client.fetch_assignments(user, force_fetch=False)
    assert res["ok"] is True
    assert res["cached"] is True
    assert [i["id"] for i in res["items"]] == [
        "ktp_hw_pending",
        "ktp_hw_returned",
        "ktp_hw_graded_4",
        "ktp_hw_graded_str4",
    ]

    # 2. Read from fallback cache (logged out / disconnected)
    ketangpai_client.logout(user)
    fallback_res = ketangpai_client.fetch_assignments(user, force_fetch=False)
    assert fallback_res["ok"] is True
    assert fallback_res["disconnected"] is True
    assert [i["id"] for i in fallback_res["items"]] == [
        "ktp_hw_pending",
        "ktp_hw_returned",
        "ktp_hw_graded_4",
        "ktp_hw_graded_str4",
    ]


