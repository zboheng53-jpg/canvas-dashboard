"""Run the real application on localhost with isolated, disposable acceptance data."""
import sys
import os
import json
import argparse
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--data-dir", type=Path, help="Reuse an existing isolated acceptance directory")
parser.add_argument("--scenario", choices=("normal", "empty", "dense"), default="normal")
parser.add_argument("--port", type=int, default=5000)
parser.add_argument("--check", action="store_true", help="Validate the seeded scenario without serving")
args = parser.parse_args()
if not 1 <= args.port <= 65535:
    parser.error("Port must be between 1 and 65535")
if args.data_dir:
    PREVIEW_DATA = args.data_dir.resolve(strict=True)
    if PREVIEW_DATA.parent != Path(tempfile.gettempdir()).resolve() or not PREVIEW_DATA.name.startswith("canvas-workspace-preview-"):
        parser.error("Only an existing canvas-workspace-preview-* temporary directory can be reused")
else:
    PREVIEW_DATA = Path(tempfile.mkdtemp(prefix="canvas-workspace-preview-"))
# Select the root before importing any module that derives credential/cache paths.
os.environ["CANVAS_DASHBOARD_DATA_DIR"] = str(PREVIEW_DATA)
import auth
import user_paths

seed_preview = not (PREVIEW_DATA / "users.json").exists()
metadata = PREVIEW_DATA / "preview.json"
if not seed_preview:
    if not metadata.exists() or json.loads(metadata.read_text(encoding="utf-8"))["scenario"] != args.scenario:
        parser.error("Existing data belongs to a different/legacy scenario. Start a fresh preview.")

import app as dashboard
import ketangpai_client
import platform_http
import platform_sync
from services import academic as academic_service
from services import academic_changes
from services import workspace as workspace_service
from storage import read_json_file, write_json_file
import project_store
import schedule_store
import tag_store
import time
from flask import redirect, session, jsonify

dashboard.app.config["SESSION_COOKIE_SECURE"] = False
dashboard.app.jinja_env.auto_reload = True
# Deliberate fixture values: this preview does not fetch live weather or upstream platforms.
preview_weather = dict(ok=True, temperature=26.3, humidity=62, weather_desc="晴间多云（示例）", weather_emoji="☀️", weather_code=2)
dashboard.app.view_functions["api_weather"] = lambda: jsonify(preview_weather)
dashboard._fetch_weather_payload = lambda campus: {**preview_weather, "campus": campus}
dashboard._weather_cache.update({key: {"data": dashboard._fetch_weather_payload(key), "cached_at": time.time()}
                                 for key in dashboard.WEATHER_CAMPUSES})
# The acceptance preview never uses the local authenticated CDP holiday browser.
academic_service._get_holidays = lambda: []
if args.scenario != "empty":
    dashboard.has_feed_url = lambda username: username == "preview"
    dashboard.has_haoke_credentials = lambda username: username == "preview"
    ketangpai_client.has_token = lambda username: username == "preview"
    dashboard.refresh_canvas_in_background = lambda username, force=False: False
    dashboard.refresh_haoke_in_background = lambda username, force=False: False
    platform_http.start_refresh = lambda username, platform, *, retry_reauth=False: False
if seed_preview:
    auth.register("preview", "local-preview-only-2026")
    metadata.write_text(json.dumps({"scenario": args.scenario}), encoding="utf-8")
if seed_preview and args.scenario != "empty":
    today = datetime.now(timezone(timedelta(hours=8))).date()
    day = lambda offset: (today + timedelta(days=offset)).isoformat()
    due_iso = lambda offset: f"{day(offset)}T23:59:00+08:00"
    u_dir = user_paths.user_dir("preview")
    u_dir.mkdir(parents=True, exist_ok=True)

    (u_dir / "canvas_cache.json").write_text(json.dumps([
        {
            "id": "canvas:assignment:preview-1",
            "title": "自动控制原理第五次作业",
            "course": "自动控制原理",
            "due_str": day(2),
            "due_ts": due_iso(2),
            "item_type": "assignment",
            "type": "作业",
            "url": "",
        },
        {
            "id": "canvas:assignment:preview-2",
            "title": "数字信号处理实验预习报告",
            "course": "数字信号处理",
            "due_str": day(4),
            "due_ts": due_iso(4),
            "item_type": "assignment",
            "type": "作业",
            "url": "",
        },
    ], ensure_ascii=False), encoding="utf-8")
    (u_dir / "haoke_cache.json").write_text(json.dumps([
        {
            "id": 9101,
            "title": "高等数学第七章课后习题",
            "course": "高等数学",
            "due_str": day(1),
            "due_ts": due_iso(1),
            "item_type": "assignment",
            "type": "作业",
            "url": "",
        },
        {
            "id": 9102,
            "title": "第 16 周课件与例题讲义",
            "course": "高等数学",
            "due_str": "",
            "due_ts": None,
            "item_type": "material",
            "type": "资料",
            "url": "",
        },
        {
            "id": 9103,
            "title": "实验课教室变更至北楼 229 通知",
            "course": "自动控制原理",
            "due_str": "",
            "due_ts": None,
            "item_type": "notice",
            "type": "通知",
            "url": "",
        },
        {
            "id": 9104,
            "title": "本周课堂考勤签到",
            "course": "概率论与数理统计",
            "due_str": day(0),
            "due_ts": due_iso(0),
            "item_type": "checkin",
            "type": "签到",
            "url": "",
        },
    ], ensure_ascii=False), encoding="utf-8")
    (u_dir / "ketangpai_cache.json").write_text(json.dumps({
        "_ts": time.time(),
        "sync_complete": True,
        "courses": [{"id": "ktp-c1", "name": "概率论与数理统计"}],
        "items": [
            {
                "id": "ktp_preview_1",
                "title": "概率论随堂测验三",
                "course": "概率论与数理统计",
                "course_id": "ktp-c1",
                "due_str": day(3),
                "due_ts": due_iso(3),
                "item_type": "quiz",
                "type": "测验",
                "url": "",
            },
        ],
    }, ensure_ascii=False), encoding="utf-8")
    for _plat in ("canvas", "haoke", "ketangpai"):
        platform_sync.mark_connected("preview", _plat)
        platform_sync.record_result(
            "preview",
            _plat,
            ok=True,
            has_cache=True,
            sync_state="complete_success",
            directory_confirmed=True,
        )

    # Simulate a second sync after the first visit, using only disposable preview data.
    academic_changes.ensure_baseline("preview")
    canvas = read_json_file(u_dir / "canvas_cache.json", [])
    canvas[1].update(due_ts=due_iso(1), due_str=day(1))
    write_json_file(u_dir / "canvas_cache.json", canvas)
    haoke = read_json_file(u_dir / "haoke_cache.json", [])
    haoke.extend([
        {"id": 9200, "title": "第八章 多元函数微分法", "course": "高等数学", "type": "作业",
         "item_type": "assignment", "due_str": day(5), "due_ts": due_iso(5), "url": ""},
        {"id": 9201, "title": "运算放大器实验指导书", "course": "模拟电子技术", "type": "资料",
         "item_type": "material", "due_str": "", "due_ts": None, "url": ""},
    ])
    write_json_file(u_dir / "haoke_cache.json", haoke)
    for source in ("canvas", "haoke"):
        platform_sync.record_result("preview", source, ok=True, has_cache=True, directory_confirmed=True)

    lab_tag = tag_store.create_tag("preview", "实验", "indigo")
    eng_tag = tag_store.create_tag("preview", "英语", "emerald")

    english = project_store.create_track("preview", {
        "name": "英语｜六级学习与持续提升",
        "objective": "稳定练习，记录听辨和词汇的进步",
        "due_date": day(25),
    })
    listening = project_store.create_task("preview", english["id"], {
        "name": "完成听力诊断与核心词复习",
        "details": "1. 用一段真题完成听力并对照原文。\n2. 区分词汇不认识与听音辨认困难。\n3. 学习 5–8 个核心词，遮住释义回忆。\n完成标准：留下主要障碍与待复习词。",
        "estimate_minutes": 25,
        "highlighted": True,
        "tag_id": eng_tag["id"],
        "request_id": "preview-track-english-1",
    })
    gym = project_store.create_track("preview", {
        "name": "健身｜稳定训练与引体进步",
        "objective": "建立可持续的训练节奏",
    })
    project_store.create_task("preview", gym["id"], {
        "name": "完成一次基础力量训练",
        "details": "按熟悉动作练习，记录感受和完成情况。",
        "due_date": day(2),
        "estimate_minutes": 45,
        "request_id": "preview-track-gym-1",
    })
    research = project_store.create_track("preview", {
        "name": "科研｜导师沟通与文献整理",
        "objective": "等待资料，收到后整理问题",
    })
    project_store.pause_track("preview", research["id"])
    project_store.create_track("preview", {
        "name": "竞赛｜TU 主线与技术积累",
        "objective": "逐步沉淀技术笔记",
    })

    workspace_service._create_custom_action("preview", {
        "text": "提交自动控制实验报告",
        "details": "示例责任事项：核对实验图表并提交报告。\n请勿将此数据视为真实课程要求。",
        "due_date": day(2),
        "tag_id": lab_tag["id"],
        "request_id": "preview-homework",
    })
    workspace_service._create_custom_action("preview", {
        "text": "确认项目组会材料（暂缓示例）",
        "due_date": day(5),
        "tracking_state": "someday",
        "request_id": "preview-meeting",
    })
    for title, offset in (("截止规则示例：未完成逾期（红色）", -1),
                          ("截止规则示例：今日截止（黄色）", 0)):
        workspace_service._create_custom_action("preview", {
            "text": title,
            "due_date": day(offset),
            "request_id": "preview-" + title,
        })

    schedule_store.create_item("preview", "one_off", {"title": "提交自动控制实验报告", "date": day(0), "start_time": "16:00", "end_time": "16:45", "location": "图书馆"})
    schedule_store.create_item("preview", "one_off", {"title": listening.get("name") or listening["text"], "date": day(1), "start_time": "19:00", "end_time": "19:25", "location": ""})
    schedule_store.create_item("preview", "recurring", {"title": "每周英语练习", "weekday": (today.weekday()+3)%7, "start_date": day(0), "end_date": day(20), "start_time": "19:00", "end_time": "19:25", "enabled": True})
    schedule_store.save_courses("preview", "本地验收 · 示例课表", day(-today.weekday()), [{"name": "自动控制原理（示例）", "teacher": "示例教师", "sessions": [{"weekday": today.weekday(), "weeks": [], "start_time": "09:50", "end_time": "11:25", "location": "北楼 229"}]}], datetime.now(timezone.utc).isoformat())

    if args.scenario == "dense":
        for index in range(20):
            workspace_service._create_custom_action("preview", {
                "text": f"密集验收 {index + 1}：核对自动控制实验报告与课程资料中的长标题展示",
                "due_date": day(index % 7 - 2),
                "tag_id": lab_tag["id"] if index % 2 == 0 else eng_tag["id"],
                "request_id": f"dense-{index}",
            })
        for index in range(10):
            project_store.create_task("preview", english["id"], {
                "name": f"听力练习与错题复盘 {index + 1}",
                "highlighted": index < 4,
                "details": "展开后应完整显示执行说明，保存后状态保持一致。",
                "request_id": f"dense-track-{index}",
            })


dashboard._LOGIN_EXEMPT_ENDPOINTS.add("workspace_preview_login")


@dashboard.app.route("/preview-login")
def workspace_preview_login():
    account_id, version = auth.session_identity("preview")
    session.clear()
    session.update(username="preview", account_id=account_id, session_version=version)
    dashboard._refresh_session_activity(force=True)
    return redirect("/")


@dashboard.app.after_request
def label_preview(response):
    if response.mimetype == "text/html":
        text = response.get_data(as_text=True)
        text = text.replace('添加新待办…', '本地验收示例：添加新待办…')
        response.set_data(text)
    return response


if __name__ == "__main__":
    print(f"Isolated acceptance data: {PREVIEW_DATA}", flush=True)
    print(f"Scenario: {args.scenario}; open http://127.0.0.1:{args.port}/preview-login", flush=True)
    if args.check:
        with dashboard.app.test_client() as client:
            response = client.get("/preview-login", follow_redirects=True)
            assert response.status_code == 200
            assert client.get("/api/actions").status_code == 200
            assert client.get("/healthz").status_code == 200
        print("Preview check passed", flush=True)
        sys.exit(0)
    dashboard.app.run(host="127.0.0.1", port=args.port, debug=False, threaded=True)
