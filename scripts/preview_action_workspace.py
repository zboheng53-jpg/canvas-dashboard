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
from services import academic as academic_service
from services import workspace as workspace_service
import project_store
import schedule_store
import tag_store
from flask import redirect, session, jsonify

dashboard.app.config["SESSION_COOKIE_SECURE"] = False
dashboard.app.jinja_env.auto_reload = True
# Deliberate fixture values: this preview does not fetch live weather.
dashboard.app.view_functions["api_weather"] = lambda: jsonify(ok=True, temperature=26.3, humidity=62, weather_desc="晴间多云（示例）", weather_emoji="☀️", weather_code=2)
# The acceptance preview never uses the local authenticated CDP holiday browser.
academic_service._get_holidays = lambda: []
if seed_preview:
    auth.register("preview", "local-preview-only-2026")
    metadata.write_text(json.dumps({"scenario": args.scenario}), encoding="utf-8")
if seed_preview and args.scenario != "empty":
    today = datetime.now(timezone(timedelta(hours=8))).date()
    day = lambda offset: (today + timedelta(days=offset)).isoformat()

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
