# 「启枢」后端架构、状态语义与 100x 性能重构蓝图

> **日期**：2026-12-26  
> **状态**：Phase 1–4 改造已在本地分支 `codex/arch-refactor-phase4`（`6ca7e5b`）实现并完成隔离回归与压测验证；**尚未合入 `main`、未推送远端、未部署生产**。主 Web 路径当前仍运行优化后的 JSON 存储（`db.py` SQLite WAL 23 表底座、`credential_vault.py`、`platforms/`、`sync_worker.py` 与 `scripts/migrate_to_sqlite.py` 已就绪待切换，切换前 Gunicorn 保持 `WORKERS=1, THREADS=16`）。  
> **核心原则**：**给用户减负，性能只在不影响用户体感的情况下尽可能省**；不增加 2C8G 服务器资源，不牺牲功能、正确性、稳定性与可维护性。

---

## 一、已锁定的产品行为与语义决策

| 编号 | 维度 | 定案 |
|---|---|---|
| 1 | 上游已交 vs 本地勾选 | 上游识别已提交 → 自动归「已完成」；用户本地手动取消完成 → **以本地为准**（下次同步不覆盖）；本地勾完成但平台未交 → 归入已完成并透出弱提示 **「本地已勾 · 平台未交」** 防漏交 |
| 2 | 完成态层级 | 用户层只区分 **「未完成 / 已完成」**（不增加「进行中」心智负担）；底层保留上游原始 `remote_status` 供防漏交与 MCP 使用 |
| 3 | 忽略 vs 已完成 | 平台「已忽略」与「已完成」**彻底拆开**，网页端与 MCP 语义完全一致 |
| 4 | 时间口径 | 全站课表与「今天」**始终锁定北京时间（`Asia/Shanghai`）**；平台 `00:00` 精确截止统一按**前一天 `23:59`** 展示与计逾期；纯日期任务统一按上海时间当日 `23:59:59` 后逾期 |
| 5 | 留存与非作业项 | 6 平台未完成过期作业统一本地留存 **30 天**（直到手动完成或忽略）；签到/资料/通知/讨论等非作业项**全量导入**并打上规范 `item_type` 支持筛选 |
| 6 | 凭据续期与掉线提醒 | 智学盟/课堂派密码登录支持用户可选「加密记住密码，过期自动无感续期」；任一平台进入 `needs_reauth` 时首页顶部展示醒目提醒横幅 |
| 7 | 后台同步与降级 | 静默用户（未开网页且无 Agent Token）改为按需同步；Agent 用户后台 15 分钟智能巡检；智慧树优先直调 API，风控回退池化无头浏览器并拉长静默周期，打开网页/手动刷新优先插队 |

---

## 二、现状瓶颈实证摘要（隔离压测基线）

在隔离临时目录（`TESTING=False`，6 平台 × 25 项缓存 + 15 自定义待办 + 8 课表）实测：
- **单用户开一次首页（13 并发 API）**：触发 **`users.json` 全量读盘解析 383 次**（`/api/schedule/today` 独占 123 次），600 用户 16 并发读 QPS 暴跌至 **38.8（~3.0 首屏/s，p95 1,659 ms）**。
- **单次创建待办**：耗时 **51.6 ms**，触发 **3 次 `os.fsync()` + 149.6 KB 重写**（`agent_changes.json` 将小事件与 6 平台大快照捆绑）。
- **单次 `get_overview`**：触发 **80–150+ 次 JSON 读盘**（`external_subtasks` N+1 + 3 遍重复聚合 + 热路径重复迁移探测）。
- **准入评估 `capacity_guard`**：600 用户耗时 **605.8 ms**（602 次目录扫盘）。
- **后台同步 `http_sync`**：仅 30 个空任务就做 **89 次 `os.fsync()`**；6 个阻塞线程混跑登录/发短信与慢同步，智慧树每轮每用户冷启独立 Python + Chromium 子进程并对首页连续 `goto` 3 次。

---

## 三、四大统一底座设计

### 3.1 单一时间引擎 (`time_semantics.py`)
- **唯一用户时区**：`SHANGHAI_TZ = timezone(timedelta(hours=8))`；所有审计时间戳（`created_at` / `updated_at` / `completed_at` / 账本 `at`）统一 `UTC Z`。
- **请求级时钟注入**：请求入口取一次 `(now_shanghai, today_iso)` 贯穿传递，禁止底层隐式调用 `date.today()` 或浏览器本地 `new Date()`。
- **核心结构 `DueSpec(kind, raw, effective_dt, due_day, due_display)`**：
  - `date_only`（`YYYY-MM-DD` / Canvas iCal 纯 `date`）：`effective_dt = 当日 23:59:59+08:00`（彻底修复 MCP 纯日期当日恒判逾期 Bug）。
  - `exact_dt`：换算上海时间后，若 `00:00:00` 则归一化为 **`dt - 1s`（前一天 `23:59:59+08:00`）**，`due_display` 显示前一天 `23:59`，与日历订阅完全一致。
  - `is_overdue(now)` 唯一公式：`effective_dt is not None and to_shanghai(now) > effective_dt`。
- **统一周次与重复待办**：
  - 学期开始日落库时即对齐周一为 `semester_start_monday`，全端统一 `(target_day - semester_start_monday).days // 7 + 1`；
  - `expand_occurrences()` 改为数学跳步定位首期，消除 `max_count=100` 静默截断。

### 3.2 统一任务状态机与账本契约
4 类事项（`platform` / `custom` / `track_step` / `recurring`）正交拆分为 4 维：
- `remote_status`: `pending | submitted | unknown`（爬虫原始细粒度映射入此，如课堂派已交/已批→`submitted`，退回/未交→`pending`）
- `local_completion`: `none | completed | reopened`（`reopened` 显式标记用户手动取消上游已交项，本地优先）
- `ignored`: `bool`（与已完成彻底正交，网页与 MCP 统一拆开）
- `tracking_state`: `active | snoozed | someday` + `snooze_until`

**核心合并规则**：
1. 暂停/已完成主线下的步骤在 Web 与 MCP 同步隐藏；
2. `ignored == True` → 独立 `ignored` 态，绝不混入已完成；
3. 完成态：`local_completion == "completed"` → 完成；`local_completion == "reopened"` → 未完成；`none` → 跟随 `remote_status == "submitted"`；
4. 防漏交提示：`unsubmitted_warning = (is_platform and is_done and remote_status == "pending")`（前端展示「本地已勾 · 平台未交」）；
5. 统一账本 `entity_id`：`platform:<source>:<item_id>`、`custom:<todo_id>`、`recurring:<series_id>:<orig_date>`、`track:<track_id>`、`tag:<tag_id>`、`schedule:<kind>:<id>`、`timetable:courses`、`preferences:agent`；修复 `unignore`/`override` 漏发账本事件 Bug。

### 3.3 统一认证凭据层 (`CredentialVault`) 与 6 平台异步采集 (`PlatformAdapter`)
- **统一加密凭据表 `platform_credentials`**：基于主密钥 + `HKDF-SHA256(account_id, platform)` 派生账户/平台独立密钥（向后兼容旧全局 Fernet 并懒升级）；Canvas iCal URL 与智慧树导出 Cookies 一并加密落库；区分 `secret_payload_enc`（长期凭据，智学盟/课堂派仅在用户勾选时存储）与 `session_payload_enc`（短期 Token/Cookie，重启不丢）。
- **统一无感续期与 `needs_reauth` 流转 (`run_with_reauth`)**：
  - 标准化 `AuthExpiredError` / `ReauthRequiredError` / `UpstreamTransientError` / `IncompleteSyncError`；
  - `AuthExpiredError` 时若允许自动续期则刷新会话原地重试 1 次；失败或无保存密码则统一置 `connection_state="needs_reauth"`，停止后台轮询，并在 `/api/bootstrap` 透出 `reauth_platforms` 触发首页顶部横幅。
  - **Fail-Closed 护栏**：课程列表接口异常严禁回退 `[]`，彻底根治好课 Token 失效清空缓存 Bug。
- **6 平台升级重点**：
  - **课堂派**：不再丢弃已完成项，直接映射 `submitted/graded/returned/pending`；
  - **智慧树**：不再丢弃「已完成」Tab，全类型采集；**Fast Path** 用导出 Cookie + 课程元信息直调 `taskList` JSON API（<2s，零浏览器内存），**Fallback Path** 仅在风控/失效时落入常驻单 Chromium 池化 `BrowserContext`（消除 3x `goto` 与 9s/课 `sleep`）；
  - **好课 / 智学盟**：全量读取 `remote_status` 与 `item_type`（保留非作业项供筛选），智学盟仅扫当前学期，好课去除冗余重叠接口，取消过点硬丢弃改走统一 30 天本地留存；
  - **Canvas / 同济 OJ**：严守现有只读边界，Canvas 纯日期不再转 `00:00`，同济 OJ 保留专用 VPN 代理与 30 天留存。

### 3.4 100x 运行时架构（2C8G 稳态 3 进程 + SQLite WAL）
```text
Nginx (:80/:443 TLS + HTTP/2 + 静态资源 + noVNC 反代)
  ├─> canvas-dashboard.service: Gunicorn 2 workers × 8 threads (吃满 2 核)
  │     ├─ SQLite WAL (data/app.db, 14 张核心表 + 独立 append-only ledger_events)
  │     ├─ /api/bootstrap 首屏聚合快照 + ETag/304 (13 请求 → 1 请求)
  │     └─ 独立交互泳道 (登录/短信/验证码/noVNC 启动, 与后台同步物理隔离)
  └─> canvas-sync-worker.service: 单进程 asyncio (合并 http_sync + agent_refresh + zhihuishu_worker)
        ├─ httpx.AsyncClient 连接池 + 两级限流 (总并发 200-300, 单账号课程并发 4)
        ├─ SQLite sync_jobs 优先级队列: P0(网页/手动插队) > P1(Agent 15min) > P2(静默按需)
        └─ 智慧树懒启动池化 Chromium (空闲 10min 自动回收)
```
- **JSON → SQLite 零丢失自动迁移**：启动独占锁写入 `app.db.migrating`（全程只读原 JSON），沿用 fail-closed 损坏校验，提交前做 9 类实体计数 + `integrity_check` + `foreign_key_check` 核验，`os.replace` 原子生效，原 JSON 归档只读留存 ≥30 天。
- **2C8G 内存预算**：稳态总占用 **~1.45 GB**，留出 **5.5–6 GB** 给突发 noVNC 交互登录（支持 6–8 并发窗口）。

---

## 四、4 阶段独立可回滚实施路线与量化验收门禁

| 阶段 | 核心范围 | 兼容与回滚 | 量化门禁（隔离压测实证） |
|---|---|---|---|
| **Phase 1：止血与首屏减负**（零存储迁移） | `auth.py` 内存 mtime 缓存与请求级单次校验、`storage.py` 去读路径 2x 重读、`http_sync.py` 去 3x `fsync`、`app.py` 关生产模板重载 + `/api/bootstrap` + ETag、`bootstrap.js` 13→1、`capacity_guard` 内存增量计数、`runtime_metrics` 批量汇总 | JSON 与旧 API 100% 不变，单 PR 可回滚 | 600u：`users.json` 读/首屏 **383 → ≤1**；等效首屏吞吐 **3/s → ≥300/s**；p95 **1659ms → ≤60ms**；`capacity_guard` **605ms → ≤5ms** |
| **Phase 2：SQLite WAL + 统一时间/状态引擎** | `db.py`（14 表 WAL + 零丢失自动迁移）、`time_semantics.py`、统一状态机（含防漏交、拆忽略、30 天留存、统一 `entity_id` 独立 `ledger_events`） | 保持现有 API 契约；原 JSON 只读归档可回退 | 5,000u：首屏吞吐 **≥1,000/s**（p95 ≤25ms）；写待办 **≤3ms / 0 大文件重写**；`changes()` **≤0.5ms**；迁移校验与 fail-closed 全绿 |
| **Phase 3：异步同步引擎 + 泳道隔离 + 6 平台统一** | `credential_vault.py`、`platforms/*` 统一适配器、`sync_worker.py`（`asyncio`+`httpx` 分层队列）、交互/同步泳道物理隔离、智慧树直调 API + 池化回退、首页 `needs_reauth` 顶栏横幅与 `item_type` 筛选 | 保留 `/api/<platform>/*` 与 202 协议；可按平台开关回退 | 合成压测：**≥200 并发 HTTP 同步**，同时交互登录/发短信 **p95 <50ms、0 个 429**；智慧树内存降 **80%+** |
| **Phase 4：2C8G 多 Worker 生产化收口** | `deploy/canvas-dashboard.service` 切 Gunicorn `2×8` + `PRAGMA data_version` 缓存失效、`deploy/run-backup.sh` 切 SQLite 在线热备、放开容量阈值、清理旧兼容分支 | release 级原子回滚 | 5,000u 2C8G：等效首屏 **≥2,000/s**（p95 ≤15ms，304 ≤3ms）；总 RSS **≤800 MB**；单机容量 **5,000+ 账号（100x+）** |
