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

import zhihuishu_store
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


def normalize_assignment(raw: dict, url: str = "", remote_status: str | None = None) -> dict:
    raw_id = raw.get("id") or raw.get("workId") or raw.get("homeworkId") or raw.get("url") or raw.get("title")
    title = raw.get("title") or raw.get("name") or raw.get("workName") or raw.get("taskName") or "智慧树任务"
    course = raw.get("course") or raw.get("courseName") or raw.get("courseTitle") or ""
    due_str = raw.get("due_str") or raw.get("endTime") or raw.get("deadline") or ""
    due_ts = raw.get("due_ts") or raw.get("endTimeStamp") or raw.get("deadlineTs")
    display_type = raw.get("type") or raw.get("typeName") or TASK_TYPE_NAMES.get(raw.get("taskType")) or "智慧树"
    item_type = _infer_item_type(raw, str(display_type))
    resolved_remote_status = _infer_remote_status(raw, explicit_status=remote_status)
    url = raw.get("url") or raw.get("href") or url
    return {
        "id": str(raw_id) if str(raw_id).startswith("zhs_") else f"zhs_{raw_id}",
        "title": str(title),
        "course": str(course),
        "due_str": str(due_str) if due_str else "",
        "due_ts": str(due_ts) if due_ts else _format_due_ts(due_str),
        "type": str(display_type),
        "item_type": item_type,
        "remote_status": resolved_remote_status,
        "url": str(url),
    }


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
    def __init__(self, items, ok: bool = True, partial: bool = False,
                 succeeded_courses: list[str] | None = None, failed_courses: list[str] | None = None):
        super().__init__(items)
        self.ok = ok
        self.partial = partial
        self.succeeded_courses = succeeded_courses or []
        self.failed_courses = failed_courses or []
        self.items = list(items)

    def get(self, key, default=None):
        if key == "ok":
            return self.ok
        if key == "partial":
            return self.partial
        if key == "items":
            return self.items
        if key == "succeeded_courses":
            return self.succeeded_courses
        if key == "failed_courses":
            return self.failed_courses
        return default

    def __getitem__(self, key):
        if isinstance(key, str):
            if hasattr(self, key):
                return getattr(self, key)
            raise KeyError(key)
        return super().__getitem__(key)


def _task_list_response_items(response) -> list[dict] | None:
    try:
        status = getattr(response, "status", None)
        if status is not None and status != 200:
            return None
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("code")
    if code is not None and code not in (200, 0):
        return None
    data = payload.get("data")
    if not isinstance(data, list):
        return None
    return data


def _fetch_course_task_items(page) -> list[dict] | None:
    """Capture both Completed (已完成 -> submitted) and Unfinished (未完成 -> pending) taskList responses."""
    _click_homework_task_type(page)
    time.sleep(0.2)

    combined: list[dict] = []
    any_ok = False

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
        completed_items = _task_list_response_items(completed_info.value)
    except Exception:
        completed_items = None

    if completed_items is not None:
        any_ok = True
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
            unfinished_items = _task_list_response_items(response_info.value)
    except Exception:
        unfinished_items = None

    if unfinished_items is not None:
        any_ok = True
        for raw in unfinished_items:
            item = dict(raw)
            item["remote_status"] = "pending"
            combined.append(item)

    return combined if any_ok else None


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


def fetch_assignments_via_api(
    cookies: list[dict] | dict | None,
    course_meta: list[dict] | None,
    session: requests.Session | None = None,
) -> AssignmentFetchResult | None:
    """Fast Path: directly query Zhihuishu taskList JSON API using exported cookies + course_meta.

    Returns AssignmentFetchResult on success, or None when cookies/meta are missing or
    API rejects with auth/risk-control error (signaling caller to fall back to headless browser).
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

        raw_items: list[tuple[dict, str]] = []
        succeeded_courses: list[str] = []
        failed_courses: list[str] = []

        for course in course_meta:
            course_name = course.get("course") or course.get("courseName") or "未命名课程"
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

            course_ok = False
            for finish_flag, r_status in ((0, "pending"), (1, "submitted")):
                params = {**base_params, "status": finish_flag, "finishStatus": finish_flag}
                try:
                    resp = sess.get(api_url, params=params, timeout=15)
                except Exception as exc:
                    logger.warning("Zhihuishu API request error for %s: %s", course_name, exc)
                    continue

                http_status = getattr(resp, "status_code", 200)
                if http_status in (401, 403):
                    return None
                try:
                    payload = resp.json()
                except Exception:
                    # HTML login redirect or anti-bot challenge page
                    return None

                if _is_api_auth_or_risk_error(payload, http_status=http_status):
                    return None

                code = payload.get("code")
                data = payload.get("data")
                if (code is None or code in (200, 0)) and isinstance(data, list):
                    course_ok = True
                    for raw in data:
                        item = dict(raw)
                        item["remote_status"] = r_status
                        if course_name and not item.get("courseName"):
                            item["courseName"] = course_name
                        raw_items.append((item, task_url))

            if course_ok:
                succeeded_courses.append(course_name)
            else:
                failed_courses.append(course_name)

        if not succeeded_courses:
            return None

        seen = set()
        items = []
        for raw, item_url in raw_items:
            item = normalize_assignment(raw, url=item_url)
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            items.append(item)

        return AssignmentFetchResult(
            items,
            ok=True,
            partial=bool(failed_courses),
            succeeded_courses=succeeded_courses,
            failed_courses=failed_courses,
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
    raw_items = []
    reached_task_page = False
    succeeded_courses = []
    failed_courses = []

    if not already_on_assignments_page:
        page.goto(ASSIGNMENTS_URL, wait_until="domcontentloaded", timeout=120_000)
        _wait_for_spa(page)
        time.sleep(0.2)
    course_links = _collect_smart_course_links(page)

    for idx, course in enumerate(course_links):
        course_name = course.get("course") or "未命名课程"
        course_page = None
        try:
            course_page = _click_course_link(page, course["href"])
            _wait_for_spa(course_page)
            time.sleep(0.2)
            if "passport" in course_page.url.lower():
                failed_courses.append(course_name)
            elif _open_task_tab(course_page, course.get("task_url", "")):
                reached_task_page = True
                _wait_for_spa(course_page)
                time.sleep(0.2)
                course_items = _fetch_course_task_items(course_page)
                if course_items is not None:
                    succeeded_courses.append(course_name)
                    for raw in course_items:
                        item = dict(raw)
                        if course.get("course") and not item.get("courseName"):
                            item["courseName"] = course["course"]
                        raw_items.append((item, course.get("task_url") or course.get("href", "")))
                else:
                    failed_courses.append(course_name)
            else:
                failed_courses.append(course_name)
        except Exception:
            failed_courses.append(course_name)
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

    if not raw_items and not reached_task_page:
        try:
            fallback = page.evaluate(
                """
                () => Array.from(document.querySelectorAll('a, [data-id], .work, .homework, .task'))
                  .map((el) => {
                    const text = (el.innerText || el.textContent || '').trim();
                    if (!text || !/(作业|考试|测试|任务)/.test(text)) return null;
                    const href = el.href || el.querySelector('a')?.href || location.href;
                    const lines = text.split(/\\n+/).map((line) => line.trim()).filter(Boolean);
                    return {
                      id: el.dataset.id || el.dataset.workId || href,
                      title: lines[0],
                      course: lines[1] || '',
                      endTime: lines.find((line) => /(截止|到期|\\d{1,2}[-/]\\d{1,2})/.test(line)) || '',
                      type: text.includes('考试') ? '考试' : text.includes('测试') ? '测试' : '作业',
                      url: href,
                    };
                  })
                  .filter(Boolean)
                """
            )
            raw_items = [(raw, "") for raw in fallback]
        except Exception:
            pass

    seen = set()
    items = []
    for raw, item_url in raw_items:
        item = normalize_assignment(raw, url=item_url)
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        items.append(item)

    if course_links:
        if failed_courses and not succeeded_courses:
            ok = False
            partial = False
        elif failed_courses and succeeded_courses:
            ok = True
            partial = True
        else:
            ok = True
            partial = False
        if ok:
            try:
                cookies = page.context.cookies()
                course_meta = _extract_course_meta(course_links)
                save_api_session_meta(username, cookies, course_meta)
            except Exception:
                pass
    else:
        # No recognized course/task response is not evidence of an empty
        # account. A changed page or login HTML must preserve the old snapshot.
        ok = False
        partial = False

    return AssignmentFetchResult(
        items,
        ok=ok,
        partial=partial,
        succeeded_courses=succeeded_courses,
        failed_courses=failed_courses,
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
