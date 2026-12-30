"""Playwright operations for the Zhihuishu background worker."""
import argparse
import json
import logging
import os
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlunparse

import requests
from cryptography.fernet import Fernet

import sync_credibility
import zhihuishu_store
from credential_vault import SchemaAnomalyError
from storage import load_or_create_bytes, read_json_file, write_json_file

logger = logging.getLogger(__name__)

LOGIN_URL = "https://passport.zhihuishu.com/login"
KEEPALIVE_URL = "https://onlineweb.zhihuishu.com/onlinestuh5"
ASSIGNMENTS_URL = "https://onlineweb.zhihuishu.com/onlinestuh5"
SMART_COURSE_HOST = "ai-smart-course-student-pro.zhihuishu.com"
TASK_LIST_URL_FRAGMENT = "kg-run-student.zhihuishu.com/student/gateway/t/task/taskList"
TASK_LIST_API_URL = f"https://{TASK_LIST_URL_FRAGMENT}"
SMART_COURSE_LINK_SELECTOR = (
    f'a[href*="{SMART_COURSE_HOST}/singleCourse/"]'
)
TASK_TAB_TEXT = "任务·作业·考试"
UNFINISHED_TAB_TEXT = "未完成"
COMPLETED_TAB_TEXT = "已完成"
MAX_API_PAGES = 10
TASK_TYPE_NAMES = {
    0: "\u77e5\u8bc6\u70b9\u5b66\u4e60",
    1: "\u4f5c\u4e1a",
    2: "\u8003\u8bd5",
    3: "\u8bdd\u9898\u8ba8\u8bba",
    4: "\u6d4b\u9a8c",
    5: "\u7b7e\u5230",
    6: "\u8d44\u6599",
    7: "\u901a\u77e5",
}
TASK_TYPE_TO_ITEM_TYPE = {
    0: "material",
    1: "assignment",
    2: "exam",
    3: "other",
    4: "quiz",
    5: "checkin",
    6: "material",
    7: "notice",
}
_API_AUTH_ERROR_CODES = {401, 403, 10001, 10002, 40001, "401", "403", "10001", "40001"}
_API_AUTH_ERROR_KEYWORDS = ("登录", "失效", "过期", "风控", "验证", "token", "unauthorized", "forbidden", "captcha")
_TASK_ID_FIELDS = ("id", "workId", "homeworkId", "taskId")
_TASK_TITLE_FIELDS = ("title", "name", "workName", "taskName")


def profile_path(username: str) -> Path:
    path = zhihuishu_store.DATA_DIR / "users" / username / "zhihuishu_chromium_profile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _pid_is_running(pid: int) -> bool:
    from login_capacity import _pid_is_running as process_alive
    return process_alive(pid)


def _profile_lock_is_stale(lock_target: str, current_host: str | None = None, pid_is_running=None) -> bool:
    current_host = current_host or socket.gethostname()
    pid_is_running = pid_is_running or _pid_is_running
    prefix = f"{current_host}-"
    if not lock_target.startswith(prefix):
        return False

    pid_text = lock_target[len(prefix):]
    if not pid_text.isdigit():
        return True
    return not pid_is_running(int(pid_text))


def _cleanup_stale_profile_lock(path: Path) -> None:
    try:
        lock_target = os.readlink(path / "SingletonLock")
    except OSError:
        return

    if not _profile_lock_is_stale(lock_target):
        return

    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (path / name).unlink()
        except FileNotFoundError:
            pass


def _format_due_ts(value) -> str | None:
    if not value:
        return None
    text = str(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).isoformat()
        except ValueError:
            pass
    return text


def smart_course_task_url(href: str) -> str:
    if not href:
        return ""

    parsed = urlparse(href)
    if SMART_COURSE_HOST not in parsed.netloc:
        return ""

    parts = parsed.path.strip("/").split("/")
    if len(parts) < 4 or parts[0] != "singleCourse":
        return ""

    if parts[1] == "taskAndExam":
        return href

    parts[1] = "taskAndExam"
    return urlunparse(parsed._replace(path="/" + "/".join(parts)))


def _extract_course_id_from_url(url: str) -> str | None:
    if not url:
        return None
    parsed = urlparse(str(url))
    parts = parsed.path.strip("/").split("/")
    if len(parts) >= 4 and parts[0] == "singleCourse" and parts[2] and parts[3]:
        return f"{parts[2]}/{parts[3]}"
    return None


def _course_scope_id(course: dict) -> str:
    if not isinstance(course, dict):
        return "unknown"
    explicit = course.get("course_id")
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    recruit_id = course.get("recruitAndCourseId")
    class_id = course.get("classId")
    if recruit_id and class_id:
        return f"{recruit_id}/{class_id}"
    for key in ("recruitAndCourseId", "classId", "courseId"):
        val = course.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    from_url = _extract_course_id_from_url(course.get("task_url") or course.get("href") or "")
    if from_url:
        return from_url
    fallback = course.get("course") or course.get("courseName")
    return str(fallback).strip() if fallback else "unknown"


def _infer_item_type(raw: dict, display_type: str) -> str:
    raw_task_type = raw.get("taskType")
    if isinstance(raw_task_type, int) and raw_task_type in TASK_TYPE_TO_ITEM_TYPE:
        return TASK_TYPE_TO_ITEM_TYPE[raw_task_type]
    if isinstance(raw_task_type, str) and raw_task_type.strip().isdigit():
        num = int(raw_task_type.strip())
        if num in TASK_TYPE_TO_ITEM_TYPE:
            return TASK_TYPE_TO_ITEM_TYPE[num]
    label = str(display_type or "").lower()
    if any(k in label for k in ("考试", "exam")):
        return "exam"
    if any(k in label for k in ("测验", "测试", "问卷", "quiz")):
        return "quiz"
    if any(k in label for k in ("作业", "assignment", "homework")):
        return "assignment"
    if any(k in label for k in ("签到", "考勤", "checkin")):
        return "checkin"
    if any(k in label for k in ("知识点", "资料", "课件", "视频", "学习", "material")):
        return "material"
    if any(k in label for k in ("通知", "公告", "notice")):
        return "notice"
    return "other"


def _infer_remote_status(raw: dict, explicit_status: str | None = None) -> str:
    if explicit_status in ("submitted", "pending", "unknown"):
        return explicit_status
    existing = raw.get("remote_status")
    if existing in ("submitted", "pending", "unknown"):
        return existing
    for field in ("isFinish", "completed", "submitted", "isSubmit"):
        if field in raw and raw[field] is not None:
            val = raw[field]
            if isinstance(val, bool):
                return "submitted" if val else "pending"
            if isinstance(val, int):
                return "submitted" if val != 0 else "pending"
    for field in ("finishStatus", "submitStatus", "status"):
        if field not in raw or raw[field] is None:
            continue
        val = raw[field]
        if isinstance(val, int):
            if val == 0:
                return "pending"
            if val in (1, 2):
                return "submitted"
        elif isinstance(val, str):
            s = val.strip().lower()
            if s in ("submitted", "completed", "finished", "done", "1", "2", "已完成", "已提交"):
                return "submitted"
            if s in ("pending", "unfinished", "unsubmitted", "0", "未完成", "未提交"):
                return "pending"
    return "unknown"


def normalize_assignment(
    raw: dict,
    url: str = "",
    remote_status: str | None = None,
    course_id: str | None = None,
) -> dict:
    if not isinstance(raw, dict):
        raise SchemaAnomalyError("智慧树任务记录格式异常，已保留上次数据", code="schema_invalid_record_type")

    raw_id = None
    for key in ("id", "workId", "homeworkId", "taskId", "url", "title", "name", "workName", "taskName"):
        val = raw.get(key)
        if val is not None and str(val).strip() != "":
            raw_id = val
            break
    if raw_id is None:
        raise SchemaAnomalyError("智慧树任务缺少唯一标识字段，已保留上次数据", code="schema_missing_id")

    title = raw.get("title") or raw.get("name") or raw.get("workName") or raw.get("taskName") or "智慧树任务"
    course = raw.get("course") or raw.get("courseName") or raw.get("courseTitle") or ""
    due_str = raw.get("due_str") or raw.get("endTime") or raw.get("deadline") or ""
    due_ts = raw.get("due_ts") or raw.get("endTimeStamp") or raw.get("deadlineTs")
    display_type = raw.get("type") or raw.get("typeName") or TASK_TYPE_NAMES.get(raw.get("taskType")) or "智慧树"
    item_type = _infer_item_type(raw, str(display_type))
    resolved_remote_status = _infer_remote_status(raw, explicit_status=remote_status)
    resolved_url = raw.get("url") or raw.get("href") or url

    resolved_course_id = course_id
    if not resolved_course_id:
        if raw.get("course_id") not in (None, ""):
            resolved_course_id = str(raw["course_id"])
        elif raw.get("recruitAndCourseId") and raw.get("classId"):
            resolved_course_id = f"{raw['recruitAndCourseId']}/{raw['classId']}"
        elif raw.get("recruitAndCourseId") or raw.get("classId") or raw.get("courseId"):
            resolved_course_id = str(raw.get("recruitAndCourseId") or raw.get("classId") or raw.get("courseId"))
        else:
            resolved_course_id = _extract_course_id_from_url(resolved_url)

    item = {
        "id": str(raw_id) if str(raw_id).startswith("zhs_") else f"zhs_{raw_id}",
        "title": str(title),
        "course": str(course),
        "due_str": str(due_str) if due_str else "",
        "due_ts": str(due_ts) if due_ts else _format_due_ts(due_str),
        "type": str(display_type),
        "item_type": item_type,
        "remote_status": resolved_remote_status,
        "url": str(resolved_url),
    }
    if resolved_course_id:
        item["course_id"] = str(resolved_course_id)
    return item


def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed. Run: python -m pip install -r requirements.txt") from exc
    return sync_playwright()


def _context_launch_options(headless: bool = True) -> dict:
    options = {
        "headless": headless,
        "viewport": {"width": 1280, "height": 900},
        "locale": "zh-CN",
    }
    executable_path = os.environ.get("ZHIHUISHU_CHROMIUM_EXECUTABLE")
    if executable_path:
        options["executable_path"] = executable_path
    return options


def _new_context(playwright, username: str, headless: bool = True):
    user_data_dir = profile_path(username)
    _cleanup_stale_profile_lock(user_data_dir)
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(user_data_dir),
        **_context_launch_options(headless),
    )


def _wait_for_spa(page, timeout: int = 20_000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass


def _course_title(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    title = lines[0]
    for suffix in ("去学习", "继续学习", "开始学习"):
        title = title.replace(suffix, "").strip()
    return title


def smart_course_link_candidates(raw_links: list[dict]) -> list[dict]:
    by_task_url = {}
    for link in raw_links:
        href = str(link.get("href") or "")
        task_url = smart_course_task_url(href)
        if not task_url:
            continue

        title = _course_title(str(link.get("text") or ""))
        existing = by_task_url.get(task_url)
        if not existing or (title and not existing.get("course")):
            by_task_url[task_url] = {
                "href": href,
                "task_url": task_url,
                "course": title,
            }
    return list(by_task_url.values())


def _collect_smart_course_links(page) -> list[dict]:
    links = page.evaluate(
        """
        (selector) => Array.from(document.querySelectorAll(selector))
          .map((el) => ({
            href: el.href,
            text: (el.innerText || el.textContent || '').trim()
          }))
          .filter((item) => item.href)
        """,
        SMART_COURSE_LINK_SELECTOR,
    )

    return smart_course_link_candidates(links)


def _has_explicit_empty_enrollment_marker(page) -> bool:
    """Return True ONLY when an authenticated course page explicitly reports 0 enrolled courses."""
    try:
        res = page.evaluate(
            """
            () => {
              const url = (location.href || '').toLowerCase();
              if (url.includes('passport') || url.includes('login')) return { empty: false };
              if (document.querySelector('input[type="password"]')) return { empty: false };
              const container = document.querySelector('.course-list, .my-course, .course-wrap, [class*="courseList"]');
              if (!container) return { empty: false };
              const text = (container.innerText || container.textContent || '').trim();
              const empty = /(暂无课程|还没有加入任何课程|暂未加入课程|当前没有课程)/.test(text);
              return { empty };
            }
            """
        )
        return isinstance(res, dict) and res.get("empty") is True
    except Exception:
        return False


def _click_course_link(page, href: str):
    before_pages = set(page.context.pages)
    clicked = page.evaluate(
        """
        (href) => {
          const el = Array.from(document.querySelectorAll('a')).find((item) => item.href === href);
          if (!el) return false;
          el.click();
          return true;
        }
        """,
        href,
    )
    if not clicked:
        page.goto(href, wait_until="domcontentloaded", timeout=90_000)
        return page

    time.sleep(0.3)
    new_pages = [candidate for candidate in page.context.pages if candidate not in before_pages]
    return new_pages[-1] if new_pages else page


def _click_text(page, text: str, timeout: int = 3_000) -> bool:
    try:
        page.get_by_text(text, exact=True).first.click(timeout=timeout)
        return True
    except Exception:
        pass

    return bool(page.evaluate(
        """
        (label) => {
          const candidates = Array.from(document.querySelectorAll('a, button, div, span, li'));
          const el = candidates.find((item) => {
            const text = (item.innerText || item.textContent || '').trim();
            return text === label;
          });
          if (!el) return false;
          el.click();
          return true;
        }
        """,
        text,
    ))


def _click_task_tab_by_keywords(page) -> bool:
    return bool(page.evaluate(
        """
        () => {
          const keywords = ['任务', '作业', '考试'];
          const candidates = Array.from(document.querySelectorAll('a, button, div, span, li'));
          const el = candidates.find((item) => {
            const text = (item.innerText || item.textContent || '').trim();
            return text.length <= 30 && keywords.every((keyword) => text.includes(keyword));
          });
          if (!el) return false;
          el.click();
          return true;
        }
        """
    ))


def _open_task_tab(page, fallback_url: str = "") -> bool:
    if "/singleCourse/taskAndExam/" in page.url:
        return True

    try:
        page.locator('a[href*="/singleCourse/taskAndExam/"]').first.click(timeout=5_000)
        _wait_for_spa(page)
        if "/singleCourse/taskAndExam/" in page.url:
            return True
    except Exception:
        pass

    if _click_text(page, TASK_TAB_TEXT, timeout=5_000) or _click_task_tab_by_keywords(page):
        _wait_for_spa(page)
        time.sleep(0.2)
        if "/singleCourse/taskAndExam/" in page.url:
            return True

    task_url = smart_course_task_url(page.url) or fallback_url
    if task_url:
        page.goto(task_url, wait_until="domcontentloaded", timeout=90_000)
        _wait_for_spa(page)
        return "/singleCourse/taskAndExam/" in page.url and "passport" not in page.url.lower()

    return False


def _click_homework_task_type(page) -> None:
    try:
        page.evaluate(
            """
            () => {
              const candidates = Array.from(document.querySelectorAll(
                '.task-type-item, [class*="task-type"], div, span'
              ));
              const el = candidates.find((item) => {
                const text = (item.innerText || item.textContent || '').trim();
                return text.startsWith('作业') && text.includes('待完成') && text.length <= 80;
              });
              if (el) el.click();
            }
            """
        )
    except Exception:
        pass


class AssignmentFetchResult(list):
    def __init__(
        self,
        items,
        ok: bool = True,
        partial: bool = False,
        succeeded_courses: list[str] | None = None,
        failed_courses: list[str] | None = None,
        *,
        sync_state: str | None = None,
        directory_confirmed: bool | None = None,
        expected_scope_count: int | None = None,
        confirmed_scopes: list[dict] | None = None,
        unconfirmed_scopes: list[dict] | None = None,
        anomaly_code: str | None = None,
        anomaly_message: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ):
        super().__init__(items)
        self.ok = ok
        self.partial = partial
        self.succeeded_courses = succeeded_courses or []
        self.failed_courses = failed_courses or []
        self.items = list(items)
        self.sync_state = sync_state
        self.directory_confirmed = directory_confirmed
        self.expected_scope_count = expected_scope_count
        self.confirmed_scopes = list(confirmed_scopes or [])
        self.unconfirmed_scopes = list(unconfirmed_scopes or [])
        self.anomaly_code = anomaly_code
        self.anomaly_message = anomaly_message
        self.error_code = error_code
        self.error_message = error_message

    def get(self, key, default=None):
        if hasattr(self, key) and not key.startswith("_"):
            return getattr(self, key)
        return default

    def __getitem__(self, key):
        if isinstance(key, str):
            if hasattr(self, key) and not key.startswith("_"):
                return getattr(self, key)
            raise KeyError(key)
        return super().__getitem__(key)


def _playwright_response_text(response) -> str | None:
    raw_text = getattr(response, "text", None)
    if callable(raw_text):
        try:
            val = raw_text()
            return val if isinstance(val, str) else None
        except Exception:
            return None
    if isinstance(raw_text, bytes):
        return raw_text.decode("utf-8", errors="replace")
    if isinstance(raw_text, str):
        return raw_text
    return None


def _task_list_response_items(response, *, raise_on_schema: bool = False) -> list[dict] | None:
    status = getattr(response, "status", None)
    if status is not None and status != 200:
        return None
    try:
        payload = response.json()
    except Exception as exc:
        if raise_on_schema:
            raw_text = _playwright_response_text(response)
            content_type = _response_content_type(response)
            if isinstance(raw_text, str):
                anomaly = sync_credibility.classify_http_200_anomaly(
                    raw_text,
                    expected_kind="json",
                    content_type=content_type,
                )
                if anomaly is not None:
                    raise SchemaAnomalyError(
                        anomaly.message,
                        code=anomaly.anomaly_code,
                        detail=anomaly.detail,
                    ) from exc
            raise SchemaAnomalyError(
                "智慧树任务接口返回非 JSON 数据，已保留上次数据",
                code="invalid_json_payload",
                detail=str(exc),
            ) from exc
        return None
    if not isinstance(payload, dict):
        if raise_on_schema:
            raise SchemaAnomalyError(
                "智慧树任务接口数据结构异常，已保留上次数据",
                code="unexpected_json_root",
            )
        return None
    code = payload.get("code")
    if code is not None and code not in (200, 0):
        return None
    if "data" not in payload or not isinstance(payload.get("data"), list) or not all(
        isinstance(row, dict) for row in payload["data"]
    ):
        if raise_on_schema:
            raise SchemaAnomalyError(
                "智慧树任务列表缺少 data 字段或格式异常，已保留上次数据",
                code="schema_invalid_list",
            )
        return None
    data = payload["data"]
    if data:
        required_groups = [_TASK_ID_FIELDS, _TASK_TITLE_FIELDS] if raise_on_schema else [_TASK_ID_FIELDS]
        anomaly = sync_credibility.validate_non_empty_records_schema(
            data,
            required_groups,
            entity_name="zhihuishu_tasks",
        )
        if anomaly is not None:
            if raise_on_schema:
                raise SchemaAnomalyError(anomaly.message, code=anomaly.anomaly_code)
            return None
    return data


def _fetch_course_task_items(page, *, raise_on_schema: bool = False) -> list[dict] | None:
    """Capture both Completed (已完成 -> submitted) and Unfinished (未完成 -> pending) taskList responses."""
    _click_homework_task_type(page)
    time.sleep(0.2)

    combined: list[dict] = []

    # 1. Capture Completed tab (已完成) instead of discarding it
    completed_items = None
    try:
        with page.expect_response(
            lambda response: TASK_LIST_URL_FRAGMENT in response.url,
            timeout=8_000,
        ) as completed_info:
            if _click_text(page, COMPLETED_TAB_TEXT, timeout=2_000):
                pass
            else:
                raise RuntimeError("completed tab not clickable")
        completed_items = _task_list_response_items(completed_info.value, raise_on_schema=raise_on_schema)
    except SchemaAnomalyError:
        if raise_on_schema:
            raise
        completed_items = None
    except Exception:
        completed_items = None

    if completed_items is not None:
        for raw in completed_items:
            item = dict(raw)
            item["remote_status"] = "submitted"
            combined.append(item)

    # 2. Capture Unfinished tab (未完成)
    unfinished_items = None
    try:
        with page.expect_response(
            lambda response: TASK_LIST_URL_FRAGMENT in response.url,
            timeout=15_000,
        ) as response_info:
            if not _click_text(page, UNFINISHED_TAB_TEXT, timeout=5_000):
                unfinished_items = None
            else:
                pass
        if response_info is not None:
            unfinished_items = _task_list_response_items(response_info.value, raise_on_schema=raise_on_schema)
    except SchemaAnomalyError:
        if raise_on_schema:
            raise
        unfinished_items = None
    except Exception:
        unfinished_items = None

    if unfinished_items is not None:
        for raw in unfinished_items:
            item = dict(raw)
            item["remote_status"] = "pending"
            combined.append(item)

    return combined if completed_items is not None and unfinished_items is not None else None


# Backward-compatible alias
_fetch_unfinished_homework_items = _fetch_course_task_items


def _api_meta_file(username: str) -> Path:
    return zhihuishu_store.DATA_DIR / "users" / username / "zhihuishu_api_meta.json"


def _fernet() -> Fernet:
    key_file = zhihuishu_store.DATA_DIR / ".encryption_key"
    return Fernet(load_or_create_bytes(key_file, Fernet.generate_key))


def save_api_session_meta(username: str, cookies: list[dict] | dict, course_meta: list[dict]) -> None:
    """Persist encrypted Zhihuishu cookies and course metadata for Fast Path API calls."""
    if not cookies or not course_meta:
        return
    try:
        enc_cookies = _fernet().encrypt(json.dumps(cookies, ensure_ascii=False).encode("utf-8")).decode("ascii")
        write_json_file(
            _api_meta_file(username),
            {
                "cookies_encrypted": enc_cookies,
                "course_meta": course_meta,
                "updated_at": time.time(),
            },
        )
    except Exception as exc:
        logger.debug("Unable to save zhihuishu API session meta: %s", exc)


def load_api_session_meta(username: str) -> tuple[list[dict] | dict | None, list[dict]]:
    """Load decrypted Zhihuishu cookies and course metadata for Fast Path API calls."""
    path = _api_meta_file(username)
    if not path.exists():
        return None, []
    try:
        data = read_json_file(path, {})
        # A successful task request does not verify that the enrolled courses
        # are still the same. Periodically rediscover them in the browser.
        if time.time() - float(data.get("updated_at") or 0) >= 24 * 60 * 60:
            return None, []
        enc = data.get("cookies_encrypted")
        course_meta = data.get("course_meta") or []
        if not enc or not isinstance(course_meta, list) or not course_meta:
            return None, []
        cookies = json.loads(_fernet().decrypt(enc.encode("ascii")).decode("utf-8"))
        return cookies, course_meta
    except Exception:
        return None, []


def _extract_course_meta(course_links: list[dict]) -> list[dict]:
    meta = []
    for link in course_links:
        task_url = link.get("task_url") or smart_course_task_url(link.get("href", ""))
        if not task_url:
            continue
        parsed = urlparse(task_url)
        parts = parsed.path.strip("/").split("/")
        query = parse_qs(parsed.query)
        entry = {
            "course": link.get("course") or "",
            "href": link.get("href") or "",
            "task_url": task_url,
        }
        if len(parts) >= 4:
            entry["recruitAndCourseId"] = parts[2]
            entry["classId"] = parts[3]
            entry["course_id"] = f"{parts[2]}/{parts[3]}"
        if query.get("mapUid"):
            entry["mapUid"] = query["mapUid"][0]
        meta.append(entry)
    return meta


def _is_api_auth_or_risk_error(payload: dict | None, http_status: int | None = None) -> bool:
    if http_status in (401, 403):
        return True
    if not isinstance(payload, dict):
        return True
    code = payload.get("code")
    if code in _API_AUTH_ERROR_CODES:
        return True
    msg = str(payload.get("message") or payload.get("msg") or "").lower()
    if any(kw in msg for kw in _API_AUTH_ERROR_KEYWORDS):
        return True
    return False


def _response_content_type(resp) -> str | None:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    try:
        ct = headers.get("Content-Type") or headers.get("content-type")
        return ct if isinstance(ct, str) else None
    except Exception:
        return None


def _parse_api_json_response(resp) -> dict:
    """Validate an HTTP 2xx Zhihuishu fast-path API response and parse its JSON dict."""
    raw_text = getattr(resp, "text", None)
    content_type = _response_content_type(resp)
    if isinstance(raw_text, (str, bytes)):
        anomaly = sync_credibility.classify_http_200_anomaly(
            raw_text,
            expected_kind="json",
            content_type=content_type,
        )
        if anomaly is not None:
            raise SchemaAnomalyError(
                anomaly.message,
                code=anomaly.anomaly_code,
                detail=anomaly.detail,
            )
    try:
        payload = resp.json()
    except Exception as exc:
        if isinstance(raw_text, (str, bytes)):
            anomaly = sync_credibility.classify_http_200_anomaly(
                raw_text,
                expected_kind="json",
                content_type=content_type,
            )
            if anomaly is not None:
                raise SchemaAnomalyError(
                    anomaly.message,
                    code=anomaly.anomaly_code,
                    detail=anomaly.detail,
                ) from exc
        raise SchemaAnomalyError(
            "智慧树接口返回非 JSON 数据，已保留上次数据",
            code="invalid_json_payload",
            detail=str(exc),
        ) from exc
    if not isinstance(payload, dict):
        raise SchemaAnomalyError(
            "智慧树接口数据结构异常，已保留上次数据",
            code="unexpected_json_root",
        )
    return payload


def _api_has_more_pages(payload: dict, current_page: int, page_count: int, total_collected: int) -> bool:
    for key in ("pages", "totalPage", "pageTotal"):
        val = payload.get(key)
        if val is not None:
            try:
                return int(val) > current_page
            except (TypeError, ValueError):
                pass
    if isinstance(payload.get("hasNext"), bool):
        return payload["hasNext"]
    for key in ("total", "totalCount"):
        val = payload.get(key)
        if val is not None:
            try:
                return int(val) > total_collected and page_count > 0
            except (TypeError, ValueError):
                pass
    return False


def fetch_assignments_via_api(
    cookies: list[dict] | dict | None,
    course_meta: list[dict] | None,
    session: requests.Session | None = None,
) -> AssignmentFetchResult | None:
    """Fast Path: directly query Zhihuishu taskList JSON API using exported cookies + course_meta.

    Returns:
      - ``AssignmentFetchResult`` on complete/partial success OR explicit ``schema_anomaly``
        (HTTP 200 HTML login page, missing ``data``, renamed ID/title fields);
      - ``None`` when cookies/meta are missing, API rejects with auth/risk-control error
        (401/403/code), or all courses fail transiently (signaling headless browser fallback).
    """
    if not cookies or not course_meta:
        return None

    owns_session = session is None
    sess = session or requests.Session()
    try:
        sess.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": f"https://{SMART_COURSE_HOST}/",
        })
        if isinstance(cookies, dict):
            for k, v in cookies.items():
                sess.cookies.set(str(k), str(v))
        elif isinstance(cookies, list):
            for c in cookies:
                if isinstance(c, dict) and c.get("name") is not None:
                    kwargs = {}
                    if c.get("domain"):
                        kwargs["domain"] = c["domain"]
                    if c.get("path"):
                        kwargs["path"] = c["path"]
                    sess.cookies.set(str(c["name"]), str(c.get("value", "")), **kwargs)
        else:
            return None

        raw_items: list[tuple[dict, str, str]] = []
        succeeded_courses: list[str] = []
        failed_courses: list[str] = []
        confirmed_scopes: list[dict] = []
        unconfirmed_scopes: list[dict] = []
        schema_errors: list[SchemaAnomalyError] = []

        for course in course_meta:
            scope_id = _course_scope_id(course)
            course_name = course.get("course") or course.get("courseName") or scope_id
            api_url = course.get("api_url") or TASK_LIST_API_URL
            task_url = course.get("task_url") or course.get("href") or ""
            base_params = dict(course.get("params") or {})
            if not base_params:
                if course.get("recruitAndCourseId"):
                    base_params["recruitAndCourseId"] = course["recruitAndCourseId"]
                if course.get("courseId"):
                    base_params["courseId"] = course["courseId"]
                if course.get("classId"):
                    base_params["classId"] = course["classId"]
                if course.get("mapUid"):
                    base_params["mapUid"] = course["mapUid"]

            course_rows: list[tuple[dict, str, str]] = []
            successful_groups = 0
            course_reason: str | None = None
            course_err_code: str | None = None
            course_schema_exc: SchemaAnomalyError | None = None

            for finish_flag, r_status in ((0, "pending"), (1, "submitted")):
                group_rows: list[tuple[dict, str, str]] = []
                group_ok = False
                page = 1

                while page <= MAX_API_PAGES:
                    params = {**base_params, "status": finish_flag, "finishStatus": finish_flag}
                    if page > 1:
                        params["pageNo"] = page
                        params["pageNum"] = page
                        params["page"] = page
                    try:
                        resp = sess.get(api_url, params=params, timeout=15)
                    except Exception as exc:
                        logger.warning("Zhihuishu API request error for %s: %s", course_name, exc)
                        course_reason = course_reason or (f"第 {page} 页请求异常" if page > 1 else "接口请求异常")
                        course_err_code = course_err_code or ("pagination_failed" if page > 1 else "network_error")
                        break

                    http_status = getattr(resp, "status_code", 200)
                    if http_status in (401, 403):
                        return None
                    if isinstance(http_status, int) and http_status >= 400:
                        course_reason = course_reason or (
                            f"第 {page} 页返回 HTTP {http_status}" if page > 1 else f"HTTP {http_status}"
                        )
                        course_err_code = course_err_code or (
                            "pagination_failed" if page > 1 else f"http_{http_status}"
                        )
                        break

                    try:
                        payload = _parse_api_json_response(resp)
                    except SchemaAnomalyError as exc:
                        course_schema_exc = course_schema_exc or exc
                        course_reason = course_reason or str(exc)
                        course_err_code = course_err_code or exc.anomaly_code
                        break

                    if _is_api_auth_or_risk_error(payload, http_status=http_status):
                        return None

                    code = payload.get("code")
                    if code not in (None, 200, 0):
                        course_reason = course_reason or str(payload.get("message") or f"接口返回异常状态码 {code}")
                        course_err_code = course_err_code or f"api_{code}"
                        break

                    if "data" not in payload or not isinstance(payload.get("data"), list):
                        exc = SchemaAnomalyError(
                            "智慧树任务列表缺少 data 字段或格式异常，已保留上次数据",
                            code="schema_invalid_list",
                        )
                        course_schema_exc = course_schema_exc or exc
                        course_reason = course_reason or str(exc)
                        course_err_code = course_err_code or exc.anomaly_code
                        break

                    data = payload["data"]
                    if data:
                        anomaly = sync_credibility.validate_non_empty_records_schema(
                            data,
                            [_TASK_ID_FIELDS, _TASK_TITLE_FIELDS],
                            entity_name="zhihuishu_tasks",
                        )
                        if anomaly is not None:
                            exc = SchemaAnomalyError(anomaly.message, code=anomaly.anomaly_code)
                            course_schema_exc = course_schema_exc or exc
                            course_reason = course_reason or str(exc)
                            course_err_code = course_err_code or exc.anomaly_code
                            break

                    for raw in data:
                        item = dict(raw)
                        item["remote_status"] = r_status
                        if course_name and not item.get("courseName"):
                            item["courseName"] = course_name
                        group_rows.append((item, task_url, scope_id))

                    if not _api_has_more_pages(payload, page, len(data), len(group_rows)):
                        group_ok = True
                        break
                    if page >= MAX_API_PAGES:
                        course_reason = course_reason or f"分页超过上限({MAX_API_PAGES}页)，数据未完整加载"
                        course_err_code = course_err_code or "pagination_overflow"
                        break
                    page += 1

                if group_ok:
                    successful_groups += 1
                    course_rows.extend(group_rows)

            if successful_groups == 2:
                succeeded_courses.append(course_name)
                confirmed_scopes.append(
                    sync_credibility.SyncScope(id=scope_id, name=course_name, status="confirmed").to_dict()
                )
                raw_items.extend(course_rows)
            else:
                failed_courses.append(course_name)
                if course_schema_exc is not None:
                    schema_errors.append(course_schema_exc)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=scope_id,
                        name=course_name,
                        status="unconfirmed",
                        reason=course_reason or "课程任务获取失败",
                        error_code=course_err_code or "course_fetch_failed",
                    ).to_dict()
                )

        if not succeeded_courses:
            if schema_errors and len(schema_errors) == len(failed_courses):
                first_exc = schema_errors[0]
                return AssignmentFetchResult(
                    [],
                    ok=False,
                    partial=False,
                    succeeded_courses=[],
                    failed_courses=failed_courses,
                    sync_state="schema_anomaly",
                    directory_confirmed=True,
                    expected_scope_count=len(course_meta),
                    confirmed_scopes=[],
                    unconfirmed_scopes=unconfirmed_scopes,
                    anomaly_code=first_exc.anomaly_code,
                    anomaly_message=str(first_exc),
                    error_code=first_exc.anomaly_code,
                    error_message=str(first_exc),
                )
            return None

        seen = set()
        items = []
        for raw, item_url, item_scope_id in raw_items:
            item = normalize_assignment(raw, url=item_url, course_id=item_scope_id)
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            items.append(item)

        if failed_courses:
            first_schema = schema_errors[0] if schema_errors else None
            return AssignmentFetchResult(
                items,
                ok=True,
                partial=True,
                succeeded_courses=succeeded_courses,
                failed_courses=failed_courses,
                sync_state="partial_success",
                directory_confirmed=True,
                expected_scope_count=len(course_meta),
                confirmed_scopes=confirmed_scopes,
                unconfirmed_scopes=unconfirmed_scopes,
                anomaly_code=first_schema.anomaly_code if first_schema else None,
                anomaly_message=str(first_schema) if first_schema else None,
                error_code="partial_fetch",
                error_message=f"部分课程抓取失败: {', '.join(failed_courses)}",
            )

        return AssignmentFetchResult(
            items,
            ok=True,
            partial=False,
            succeeded_courses=succeeded_courses,
            failed_courses=[],
            sync_state="complete_empty" if not items else "complete_success",
            directory_confirmed=True,
            expected_scope_count=len(course_meta),
            confirmed_scopes=confirmed_scopes,
            unconfirmed_scopes=[],
        )
    finally:
        if owns_session:
            sess.close()


def open_login_browser(username: str) -> None:
    with _playwright() as p:
        context = _new_context(p, username, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
        print("Complete Zhihuishu login in the opened browser, then press Enter here.")
        input()
        context.close()


def _check_session_page(page, context) -> bool:
    page.goto(KEEPALIVE_URL, wait_until="domcontentloaded", timeout=60_000)
    _wait_for_spa(page, timeout=15_000)
    time.sleep(0.2)
    url = page.url.lower()
    try:
        text = page.locator("body").inner_text(timeout=5_000).lower()
    except Exception:
        text = ""
    cookies = context.cookies()
    if "login" in url or "passport" in url:
        return False
    if "登录" in text or "login" in text:
        return False
    return bool(cookies)


def check_session(username: str, context=None) -> bool:
    if context is not None:
        page = context.pages[0] if context.pages else context.new_page()
        return _check_session_page(page, context)

    with _playwright() as p:
        ctx = _new_context(p, username)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            return _check_session_page(page, ctx)
        finally:
            ctx.close()


def _keepalive_page(page) -> bool:
    page.goto(KEEPALIVE_URL, wait_until="networkidle", timeout=60_000)
    return True


def keepalive(username: str, context=None) -> bool:
    if context is not None:
        page = context.pages[0] if context.pages else context.new_page()
        return _keepalive_page(page)

    with _playwright() as p:
        ctx = _new_context(p, username)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            return _keepalive_page(page)
        finally:
            ctx.close()


def _fetch_assignments_page(page, username: str, already_on_assignments_page: bool = False) -> AssignmentFetchResult:
    raw_items: list[tuple[dict, str, str]] = []
    reached_task_page = False
    succeeded_courses: list[str] = []
    failed_courses: list[str] = []
    confirmed_scopes: list[dict] = []
    unconfirmed_scopes: list[dict] = []
    schema_errors: list[SchemaAnomalyError] = []
    auth_redirect_count = 0

    if not already_on_assignments_page:
        page.goto(ASSIGNMENTS_URL, wait_until="domcontentloaded", timeout=120_000)
        _wait_for_spa(page)
        time.sleep(0.2)
    course_links = _collect_smart_course_links(page)

    for idx, course in enumerate(course_links):
        scope_id = _course_scope_id(course)
        course_name = course.get("course") or scope_id or "未命名课程"
        course_page = None
        try:
            course_page = _click_course_link(page, course["href"])
            _wait_for_spa(course_page)
            time.sleep(0.2)
            if "passport" in course_page.url.lower():
                auth_redirect_count += 1
                failed_courses.append(course_name)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=scope_id,
                        name=course_name,
                        status="unconfirmed",
                        reason="跳转至登录页",
                        error_code="auth_redirect",
                    ).to_dict()
                )
            elif _open_task_tab(course_page, course.get("task_url", "")):
                reached_task_page = True
                _wait_for_spa(course_page)
                time.sleep(0.2)
                try:
                    course_items = _fetch_course_task_items(course_page, raise_on_schema=True)
                except TypeError:
                    course_items = _fetch_course_task_items(course_page)
                if course_items is not None:
                    if course_items:
                        anomaly = sync_credibility.validate_non_empty_records_schema(
                            course_items,
                            [_TASK_ID_FIELDS, _TASK_TITLE_FIELDS],
                            entity_name="zhihuishu_tasks",
                        )
                        if anomaly is not None:
                            raise SchemaAnomalyError(anomaly.message, code=anomaly.anomaly_code)
                    succeeded_courses.append(course_name)
                    confirmed_scopes.append(
                        sync_credibility.SyncScope(id=scope_id, name=course_name, status="confirmed").to_dict()
                    )
                    for raw in course_items:
                        item = dict(raw)
                        if course.get("course") and not item.get("courseName"):
                            item["courseName"] = course["course"]
                        raw_items.append((item, course.get("task_url") or course.get("href", ""), scope_id))
                else:
                    failed_courses.append(course_name)
                    unconfirmed_scopes.append(
                        sync_credibility.SyncScope(
                            id=scope_id,
                            name=course_name,
                            status="unconfirmed",
                            reason="未能捕获课程任务接口响应",
                            error_code="task_response_missing",
                        ).to_dict()
                    )
            else:
                failed_courses.append(course_name)
                unconfirmed_scopes.append(
                    sync_credibility.SyncScope(
                        id=scope_id,
                        name=course_name,
                        status="unconfirmed",
                        reason="无法进入任务页面",
                        error_code="task_tab_unreachable",
                    ).to_dict()
                )
        except SchemaAnomalyError as exc:
            schema_errors.append(exc)
            failed_courses.append(course_name)
            unconfirmed_scopes.append(
                sync_credibility.SyncScope(
                    id=scope_id,
                    name=course_name,
                    status="unconfirmed",
                    reason=str(exc),
                    error_code=exc.anomaly_code,
                ).to_dict()
            )
        except Exception as exc:
            failed_courses.append(course_name)
            unconfirmed_scopes.append(
                sync_credibility.SyncScope(
                    id=scope_id,
                    name=course_name,
                    status="unconfirmed",
                    reason=f"抓取异常: {type(exc).__name__}",
                    error_code="course_fetch_exception",
                ).to_dict()
            )
        finally:
            if course_page is not None and course_page is not page:
                try:
                    course_page.close()
                except Exception:
                    pass
            elif idx + 1 < len(course_links):
                try:
                    page.goto(ASSIGNMENTS_URL, wait_until="domcontentloaded", timeout=120_000)
                    _wait_for_spa(page)
                    time.sleep(0.2)
                except Exception:
                    pass

    if not course_links:
        if _has_explicit_empty_enrollment_marker(page):
            return AssignmentFetchResult(
                [],
                ok=True,
                partial=False,
                succeeded_courses=[],
                failed_courses=[],
                sync_state="complete_empty",
                directory_confirmed=True,
                expected_scope_count=0,
                confirmed_scopes=[],
                unconfirmed_scopes=[],
            )
        # Zero course_links without an explicit empty-enrollment marker MUST fail closed
        # as schema_anomaly (SPA redesign or login gate), protecting the old cache.
        return AssignmentFetchResult(
            [],
            ok=False,
            partial=False,
            succeeded_courses=[],
            failed_courses=[],
            sync_state="schema_anomaly",
            directory_confirmed=False,
            expected_scope_count=None,
            confirmed_scopes=[],
            unconfirmed_scopes=[],
            anomaly_code="zhihuishu_course_list_missing",
            anomaly_message="智慧树课程列表未识别，已保留上次数据",
            error_code="fetch_failed",
            error_message="智慧树课程列表未识别，已保留上次数据",
        )

    seen = set()
    items = []
    for raw, item_url, item_scope_id in raw_items:
        item = normalize_assignment(raw, url=item_url, course_id=item_scope_id)
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        items.append(item)

    if failed_courses and not succeeded_courses:
        if auth_redirect_count == len(failed_courses) and auth_redirect_count > 0:
            return AssignmentFetchResult(
                [],
                ok=False,
                partial=False,
                succeeded_courses=[],
                failed_courses=failed_courses,
                sync_state="auth_expired",
                directory_confirmed=True,
                expected_scope_count=len(course_links),
                confirmed_scopes=[],
                unconfirmed_scopes=unconfirmed_scopes,
                error_code="needs_reauth",
                error_message="智慧树登录态失效",
            )
        all_schema = len(schema_errors) == len(failed_courses) and len(schema_errors) > 0
        if all_schema:
            first_exc = schema_errors[0]
            return AssignmentFetchResult(
                [],
                ok=False,
                partial=False,
                succeeded_courses=[],
                failed_courses=failed_courses,
                sync_state="schema_anomaly",
                directory_confirmed=True,
                expected_scope_count=len(course_links),
                confirmed_scopes=[],
                unconfirmed_scopes=unconfirmed_scopes,
                anomaly_code=first_exc.anomaly_code,
                anomaly_message=str(first_exc),
                error_code=first_exc.anomaly_code,
                error_message=str(first_exc),
            )
        return AssignmentFetchResult(
            [],
            ok=False,
            partial=False,
            succeeded_courses=[],
            failed_courses=failed_courses,
            sync_state="transient_failure",
            directory_confirmed=True,
            expected_scope_count=len(course_links),
            confirmed_scopes=[],
            unconfirmed_scopes=unconfirmed_scopes,
            error_code="fetch_failed",
            error_message=f"抓取失败: 全部课程抓取失败 ({', '.join(failed_courses)})",
        )

    if failed_courses and succeeded_courses:
        first_schema = schema_errors[0] if schema_errors else None
        try:
            cookies = page.context.cookies()
            course_meta = _extract_course_meta(course_links)
            save_api_session_meta(username, cookies, course_meta)
        except Exception:
            pass
        return AssignmentFetchResult(
            items,
            ok=True,
            partial=True,
            succeeded_courses=succeeded_courses,
            failed_courses=failed_courses,
            sync_state="partial_success",
            directory_confirmed=True,
            expected_scope_count=len(course_links),
            confirmed_scopes=confirmed_scopes,
            unconfirmed_scopes=unconfirmed_scopes,
            anomaly_code=first_schema.anomaly_code if first_schema else None,
            anomaly_message=str(first_schema) if first_schema else None,
            error_code="partial_fetch",
            error_message=f"部分课程抓取失败: {', '.join(failed_courses)}",
        )

    try:
        cookies = page.context.cookies()
        course_meta = _extract_course_meta(course_links)
        save_api_session_meta(username, cookies, course_meta)
    except Exception:
        pass
    return AssignmentFetchResult(
        items,
        ok=True,
        partial=False,
        succeeded_courses=succeeded_courses,
        failed_courses=[],
        sync_state="complete_empty" if not items else "complete_success",
        directory_confirmed=True,
        expected_scope_count=len(course_links),
        confirmed_scopes=confirmed_scopes,
        unconfirmed_scopes=[],
    )


def fetch_assignments(username: str, context=None) -> AssignmentFetchResult:
    if context is not None:
        page = context.pages[0] if context.pages else context.new_page()
        return _fetch_assignments_page(page, username)

    with _playwright() as p:
        ctx = _new_context(p, username)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            return _fetch_assignments_page(page, username)
        finally:
            ctx.close()


def run_user_cycle(username: str, should_fetch: bool = False, force_fetch: bool = False, now: float | None = None) -> dict:
    with _playwright() as p:
        context = _new_context(p, username)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            # Single navigation to onlinestuh5 serves as session check, keepalive, AND assignments entry
            session_ok = _check_session_page(page, context)
            if not session_ok:
                return {"session_ok": False, "fetch_result": None}
            fetch_result = None
            if should_fetch or force_fetch:
                fetch_result = _fetch_assignments_page(page, username, already_on_assignments_page=True)
            return {"session_ok": True, "fetch_result": fetch_result}
        finally:
            context.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("login", "check", "keepalive", "fetch"))
    parser.add_argument("--username", required=True)
    args = parser.parse_args(argv)

    if args.command == "login":
        open_login_browser(args.username)
    elif args.command == "check":
        print("session OK" if check_session(args.username) else "session missing")
    elif args.command == "keepalive":
        print("keepalive OK" if keepalive(args.username) else "keepalive failed")
    elif args.command == "fetch":
        items = fetch_assignments(args.username)
        print(f"fetched {len(items)} items")
    return 0


if __name__ == "__main__":
    sys.exit(main())
