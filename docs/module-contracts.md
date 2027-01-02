# 架构与业务约束

本页保存当前模块边界与业务不变量。修改模块前阅读对应段落。产品方向见[启枢产品定位与范围](product-direction.md)。开发和发布流程以 [development.md](development.md) 为准。业务约束变更同步本页，无需复制回 AGENTS.md。

## 项目结构

```text
canvas-dashboard/
├── app.py                         # Flask 组装、认证边界、账户/平台路由与导出
├── routes/                        # planning / agent_v2 / bootstrap Blueprint；保持既有 API URL
├── services/                      # workspace 共用操作/投影、academic 学期/节假日
├── web_common.py                  # HTTP 校验、错误与 Agent 认证工具
├── time_semantics.py              # 统一时间语义引擎：上海时区截止解析、教学周对齐与 UTC Z 审计时间
├── task_state.py                  # 统一任务状态机：四维正交状态解析、二元完成态与未交警告
├── login_capacity.py              # 单 Web 进程共享的远程认证窗口容量限制
├── capacity_guard.py              # 上线前注册容量保护：准入阈值、fail-closed 判断与公开说明
├── auth.py                        # 站点多用户系统、密码哈希与旧数据迁移
├── user_paths.py                  # 用户独立数据路径管理 (data/users/<username>/)
├── storage.py                     # 并发安全 JSON 读写、原子替换与 WAL 恢复钩子
├── tx_wal.py                      # 账户级轻量 JSON WAL：跨文件事务恢复、幂等重试、fail-closed 损坏保护与故障注入
├── sync_credibility.py            # 6 平台同步可信度单一真相源：6 态同步模型、结构异常判定与多端统一文案
├── db.py                          # SQLite WAL 引擎、23 表 DDL（20 业务 + 3 全局/迁移）、零丢失 JSON 迁移器、Repository 与热备
├── credential_vault.py            # 凭据保险库：HKDF-SHA256 账户×平台隔离密钥与自动续期中间件
├── platforms/                     # 统一平台适配器协议 (base.py)、30 天未完成留存与 6 平台桥接 (adapters.py)
├── sync_worker.py                 # 独立异步同步 Worker：P0/P1/P2 分层队列、双级限流与版本护栏
├── remote_operations.py           # 物理隔离交互泳道 (interactive_lane) 与异步操作状态表
├── http_sync.py                   # 共享有界后台 HTTP 刷新执行器
├── tongji_timetable.py            # 一网通办课表 CDP 抓取与解析
├── tongji_login_sessions.py       # 同济加强认证短时 noVNC 窗口
├── schedule_store.py              # 课程与日程项存储
├── project_store.py               # 长期主线存储与 v3->v4 迁移
├── tag_store.py                   # 用户自定义标签注册表 (custom_tags.json)
├── action_contract.py             # 事项字段校验、跟踪状态、幂等与版本冲突
├── workspace_agenda.py            # 统一事项引用与日期范围议程
├── canvas_auth.py                 # Canvas iCal 订阅抓取与解析
├── haoke_client.py                # 好课 API 客户端与缓存管理
├── zhixuemeng_client.py           # 智学盟客户端 (Token/课程/作业与可选记住密码自动续期)
├── zhihuishu_store.py             # 智慧树缓存、状态与配置
├── zhihuishu_worker.py            # 智慧树后台多进程刷新 Worker
├── zhihuishu_browser.py           # 智慧树 API 快速路径与 Playwright 浏览器自动化
├── zhihuishu_login_sessions.py    # 智慧树短时 noVNC 登录窗口
├── recurring_todo_store.py        # 原生重复待办系列、数学跳跃展开与独立完成状态
├── external_subtasks.py           # 外部平台作业子任务持久化与装配
├── ketangpai_client.py            # 课堂派客户端 (短信/密码/课程/作业与可选记住密码自动续期)
├── tongji_oj_client.py            # 同济OJ竞教融合实训平台客户端 (统一身份认证/作业列表)
├── agent_auth.py                  # Agent API 独立安全凭据、三档权限与 Token 管理
├── agent_ledger.py                # 账户级全实体变动游标账本 (agent_changes.json + 解耦快照 agent_snapshots.json)
├── frontend/                      # 可独立打开的前端工作区
│   ├── templates/                 # index.html 壳层；dashboard 各视图独立模板
│   └── assets/                    # css、js 与 downloads；仍通过 /static/ 提供
├── scripts/                       # 开发/测试/备份、SQLite 迁移与只读 6 平台对账工具 (reconcile_platforms_readonly.py)
├── tests/                         # Pytest 单元测试与 Playwright 回归测试
├── deploy/                        # Nginx、Gunicorn 与 sync-worker systemd 部署配置
├── data/                          # 本地运行时数据 (不可随意篡改)
└── AGENTS.md                      # 规范指引（规则正文）
```

## 架构与平台核心机制

- **小范围开放与维护**：账户各自独立，不提供团队共享。左侧「上手指南」先辨析待办、项目、日程与各入口的分工，再按功能逐段说明，附 Canvas 日历馈送截图与手机日历订阅教程，底部提供最近更新；用户可感知的变化同步 `CHANGELOG.md`，实际部署后才标注发布日期。容量与运营判断见 `docs/small-group-launch.md`。`CANVAS_DASHBOARD_REGISTRATION_ENABLED` 控制新注册；`capacity_guard.py` 在总账户 60、近 14 天活跃账户 40 或已连接平台合计 180 达到时自动关闭新注册（`CANVAS_DASHBOARD_CAPACITY_*` 覆盖，单条设 0 表示不限制），注册页左侧介绍不变、右侧改为说明，登录页同步提示，已有账户不受影响；两类 noVNC 窗口共享 `CANVAS_DASHBOARD_LOGIN_MAX_SESSIONS`（默认 3，单容器默认 `768m` / `0.75` CPU / `384` PID），满载返回可重试的 429。Canvas 馈送仅接受管理员信任域名的 HTTPS/443，禁止重定向。
- **文件边界**：`app.py` 保留全局 Session/CSRF/限流中间件；事项和 Agent API 分别注册到 `routes/`，共享操作位于 `services/`。`index.html` 仅组装视图与脚本；普通脚本仍共享全局，依赖顺序明确保留在模板中，启动统一在 `bootstrap.js`，不在业务视图重复初始化。

- **存储、轻量 JSON WAL 与跨文件一致性 (`storage.py`, `tx_wal.py`, `agent_ledger.py`)**：
  - JSON 仍是 Web、MCP、Agent HTTP 与日历的唯一权威存储；读写使用绝对路径加锁，写操作采用临时文件 + 原子替换 (`atomic replace`)。
  - 数据文件损坏时 `fail-closed`（备份 `.corrupt` 并抛出 `JsonFileCorruptionError`），切勿直接用空值覆盖。
  - 同一账户的自定义 Todo 更新必须通过 `locked_json_update()`。
  - **轻量 JSON WAL (`tx_wal.py`)** 账户跨文件写入先在账户锁内校验 `account_id` 并持久化 `.tx_wal.json`，依次更新主文件、必要的次文件和账本，最后清理日志。下次访问先恢复。账本已记录 `tx_id` 时跳过该事务，防止旧日志重放覆盖后续编辑。去重受账本保留窗口限制。跨账户或损坏日志拒绝恢复，账本无法补齐时客户端按 `resync_required` 全量重拉。
  - 同步先把缓存暂存为 `.<platform>_cache.json.pending`，日志仅附缓存摘要。状态写入后校验并发布缓存，再提交快照与账本。若替换已完成，恢复时校验正式文件。内容不符则停止并保留现场。清除平台数据先撤销连接，再清理文件，删除失败保留恢复日志，后续重连受连接版本保护。
  - **消除冗余持久化**：长期主线步骤完成/撤销只更新 `custom_todos.json`（零 `projects.json` 写入）；完成数、剩余数与 `last_progress_at` 优先从步骤完成记录派生并保留撤销/删除历史回退语义。
  - **数据可靠性基线与只读对账**：`storage.py` 与 `platform_http.py` 统一校验跨平台路径/锁边界，连接与凭证写入严格绑定 `(account_id, session_version, connection_revision)`；`scripts/reconcile_platforms_readonly.py` 提供零写入 6 平台只读对账与离线 `cache-check` 自洽校验（覆盖数量/身份/截止时间/提交状态四维，区分 `retained_after_upstream_drop`，同济 OJ 严格限定 `GET /index.php/assignments` 且断言 `remote_status == "unknown"`）。 `cache-check` 只验证本地自洽性。`live` 缺凭据、缺本地缓存、存在未恢复事务或跳过来源时不能认定已完成对账。
- **用户隔离与路由**：
  - 所有 API 均需要站点 Session（除 `/healthz`、`/login`、`/register`、`/privacy`、`/welcome`、`/api/auth/*` 及 `/calendar/<token>.ics` 外）。
  - 用户独立数据存放于 `data/users/<username>/`，全局配置包含 `users.json`, `.flask_secret_key`, `.encryption_key` 等。
  - 生产 Session 必须校验不可变 `account_id` 与 `session_version`；永久删除必须经 `auth.delete_account()`，并保留不参与常规备份的删除账本以防旧备份复活账户。
- **统一时间引擎 (`time_semantics.py`)**：
  - 全站面向用户的自然日、课表周次、议程与截止日统一锁定 `Asia/Shanghai` (UTC+8)，前后端（含 `schedule.js` 周次与日历运算）使用纯上海日期计算，禁止混用宿主机本地 `Date` 方法与 `getUTC*` 造成跨日偏移；审计时间戳（`created_at`、`updated_at`、`completed_at` 与账本 `at`）统一输出 UTC ISO-8601 `Z`。
  - 截止解析由 `parse_due()` 统一裁定：纯日期（`YYYY-MM-DD` 或 `due_date_only=True`）有效截止为上海当日 `23:59:59+08:00`、展示保持 `YYYY-MM-DD`（日历导出保持全天事件）；精确零点（`00:00:00+08:00`）规范化为前一日 `23:59:59+08:00` 并展示为前一日 `YYYY-MM-DD 23:59`；非零点精确时刻保留原上海时刻。
  - 学期起始日统一通过 `normalize_semester_monday()` 对齐到所在周的周一，保证一周 7 天严格归属同一教学周；重复待办改用数学跳跃展开（解除 100 周历史硬上限）。
  - 待办及 Agent 响应保留原有日期字段，附加 `deadline` 的上海自然日、有效时刻与日期精度。浏览器分组、短标签和 72 小时统计共用有效时刻。精确截止的日历提醒按原始时刻计算。
  - 课表、议程和日程冲突检查共用发生日期规则。显式日期范围优先，带星期的课仍须匹配星期。周期时间块检查起止范围与已跳过日期，网页和 Agent 共用冲突查询。
- **统一任务状态机 (`task_state.py`, `platform_state.py`)**：
  - 全站任务（6 平台作业、自定义待办、长期主线步骤、重复待办）统一由四维正交字段经 `resolve_task_state()` 解析：`remote_status`（`pending`/`submitted`/`unknown`）、`local_completion`（`none`/`completed`/`reopened`）、`ignored`（布尔）与 `tracking_state`（`active`/`snoozed`/`someday` + 可选 `snooze_until`）。
  - **二元完成态与本地取消完成优先**：`local_completion == "completed"` 判已完成，`"reopened"` 强制判未完成（覆盖上游 `submitted`），`"none"` 才跟随 `remote_status == "submitted"`。
  - 首页单源、聚合、议程、日历和 Agent 使用同一份平台缓存与本地状态投影。历史归档、忽略和日期范围按入口需要筛选。普通待办、主线步骤和重复实例共用本地完成与跟踪规则，跳过的重复实例保留原始状态用于历史查询。
  - **已忽略与已完成严格分离**：`ignored=True`（平台 `hidden`）产出独立 `status="ignored"`，不再混入「已完成」分组或已完成计数。
  - **「本地已勾·平台未交」提示**：当平台作业本地标记已完成而上游 `remote_status == "pending"` 时，`unsubmitted_warning=True`，在 Web 与 Agent / MCP 视图均保留该警示信号。
  - **暂停 / 完成主线步骤同步隐藏**：所属主线状态为 `paused` 或 `completed` 时，`hidden_by_track=True`、`visible=False`，在 Web 待办清单与 MCP / Agent v2 列表及概览中同步隐藏。
  - 平台缓存不得被本地完成、忽略、标红、删除或标题/截止时间覆盖直接改写；统一通过各平台 `PlatformStateStore` 状态文件叠加，并允许恢复上游显示值。平台完成时保存最小快照（含 `item_type` 与 `remote_status`），以便上游列表移除后仍能查看并撤销完成。
  - 已完成任务集中显示在「已完成」区，可撤销；支持按完成时间自动清理（偏好设置 `completed_retention_days`，支持 `3`/`7`/`14`/`30` 天或 `0` 关闭，默认 `7` 天）及「已完成」标题栏右侧「清空已完成」手动清理（`POST /api/todos/completed/clear`）。普通自定义待办超期或清空后永久删除并记入 `agent_ledger`；主线步骤、重复待办及 6 平台作业仅标记首页隐藏（`completed_archived`）而不删除源记录或完成状态，从而保留长期主线进度与抽屉历史、防止重复或平台作业重新标为未完成，重新打开或再次完成时恢复显示。设为「暂缓（`snoozed`，需指定 `snooze_until`）」或「搁置（`someday`）」的事项折叠进首页「暂缓与搁置」桶且不计入活跃待办统计，到达 `snooze_until` 当日自动唤醒回到常规清单。平台作业的 `tracking_state`、`snooze_until` 与 `last_reviewed_at` 同样持久化于 `PlatformStateStore` 的 `tracking` 字段。
  - 待办清单依次展示逾期、今天（含手动星标）、近三天、以后、无日期、已完成、已忽略与暂缓与搁置；前端新增内容类型筛选（全部 / 作业测验 / 资料通知签到），缺失 `item_type` 的旧缓存兼容回退为 `assignment`。
- **首屏聚合、交互泳道隔离与后台并发 (`routes/bootstrap.py`, `remote_operations.py`, `http_sync.py`)**：
  - `GET /api/bootstrap` 保留完整聚合响应。网页今日总览用 `view=overview`，复用同一次读取的个人事项和主线，发送清单所需的行、每条主线的前两步和两日日程。两种响应各自使用弱 `ETag` 和缓存键，接口异常时前端降级回退至独立接口。日历订阅状态在打开订阅页时读取。
  - 今日总览首屏附带 `academic_changes`。首次访问以当前账本为起点，后续按平台事项引用合并新增、内容更新、改期与重新待交，优先展示截止提前。前端只展示可见来源中仍待处理的事项，详情沿用事项弹窗与同步状态。无变化时不占位。记录超过保留窗口时展示可用部分并提示核对。
  - 平台刷新后通过 `GET /api/dashboard/academic-changes` 更新摘要。关闭弹窗保留未读，点击「全部已读」用 POST 提交打开弹窗时的 `cursor` 和实际展示的 `refs`。账户内的 `academic_changes_seen.json` 只存网页进度和未展示事件序号，不改写 Agent 游标、平台缓存或完成状态。摘要读取失败不能阻断待办加载。
  - **交互泳道物理隔离**：`remote_operations.py` 的 `@background_operation`（登录、发短信、验证码、MFA/IAM、noVNC 启动等用户显式交互）运行在独立线程池 `interactive_lane`（默认 `CANVAS_DASHBOARD_INTERACTIVE_LANE_WORKERS=16`，任务表上限 `REMOTE_OPERATIONS_MAX_TASKS=192`），与 `http_sync.py` 后台周期/缓存刷新池（默认 6 线程、96 运行及排队任务）物理隔离，避免慢速同步阻塞登录或触发误 429。按账户、平台及任务类型去重；账户锁仅覆盖身份变更和最终关键写入，不覆盖整段读取或网络操作。
  - 独立待办接口的 `cache_only=1` 只读取已有缓存。进入 `needs_reauth` 后，普通网页加载与后台定时任务不再提交刷新；用户显式刷新仍可尝试一次并参与同一队列去重。临时续期服务错误记录为同步失败。任务执行和写回前核验其账户身份与连接版本，旧任务在断开、换号或清除来源数据后失效。
- **6 平台统一 30 天未完成留存与自动续期 (`platforms/`, `platform_http.py`, `platform_sync.py`)**：
  - 6 平台统一产出规范化 `item_type`（`assignment`/`exam`/`quiz`/`checkin`/`material`/`notice`/`discussion`/`other`）与 `remote_status`（`pending`/`submitted`/`unknown`），并全链路透传至 Web、`/api/bootstrap` 与 MCP / Agent v2（含 `agent_ledger` 快照）。
  - 同步写回前统一通过 `platforms/base.py::merge_platform_items_with_retention()` 结合对应平台本地状态合并旧缓存：若上游列表移出某事项，仅当其尚未忽略/删除、尚未本地完成、且非上游已交（除非本地 `reopened`）且距有效截止（或最近可见）不超过 **30 天** 时保留（标记 `retained_after_upstream_drop=True` 并累加 `missing_streak`），超期或已终态项自动淘汰。
  - 缺少应有列表结构、分页超出扫描预算或单门课读取失败时，按部分或整体失败登记。可验证的新条目正常更新，未核实课程的旧条目保持原状态、时间和缺失次数。缓存允许显式的空列表，部分失败不会推进同步成功时间。智慧树直连 HTTP 不占用浏览器配额，课程目录满 24 小时后在下一次同步重新发现。清除智慧树数据只留下用于废止旧任务的连接版本。
  - 智学盟与课堂派支持可选加密记住密码以在后台刷新遇会话失效时自动续期（续期写回须传 `bump_revision=False`，避免自触发 `http_sync` 的 `write_check` 中止）；不可续期或 401/403 时标记 `connection_state="needs_reauth"` 并驱动首页顶部重连横幅（支持暂隐而不清空失效状态）。`/api/bootstrap` 与 `/api/<platform>/todos` 中已记录的 `needs_reauth` 优先级高于「存在已保存凭据」，直到重新认证或同步成功清除。
- **凭据保险库、SQLite WAL 与异步 Sync Worker 架构契约 (`credential_vault.py`, `db.py`, `sync_worker.py`)**：
  - **`db.py`（SQLite WAL 引擎）**：动态解析 `CANVAS_DASHBOARD_DATA_DIR` 并按数据库路径隔离线程局部连接池，固定 `WAL` / `synchronous=NORMAL` / `busy_timeout=5000` / `foreign_keys=ON` 与显式 `BEGIN IMMEDIATE` 写事务；维护 23 张表 DDL（20 张业务表 + 3 张全局/迁移表）与 5 个 Repository（`UserRepo`、`LedgerRepo`、`TodoRepo`、`PlatformRepo`、`SyncJobRepo`）。零丢失幂等迁移器先写入 `app.db.migrating` 并校验 9 类实体计数、`PRAGMA integrity_check` 与 `PRAGMA foreign_key_check`，通过后再原子替换 `app.db`（不修改/删除源 JSON）；提供 `sqlite3.Connection.backup()` 在线热备（配合 `deploy/run-backup.sh` 零停机热备，且 `scripts/backup_data.py` 的删除账本应用与凭据吊销同时覆盖 JSON 与 `app.db`）。主 Web 路径当前仍以 `storage.py` JSON 为权威存储，`db.py` 与 `scripts/migrate_to_sqlite.py` 作为并行演进和运维迁移底座。
  - **`credential_vault.py`（凭据保险库）**：从 `<DATA_DIR>/.encryption_key` 主密钥经 `HKDF-SHA256(ikm=master_key, salt=account_id, info="cred:<platform>")` 派生 `(account_id, platform)` 隔离 Fernet 密钥（密文前缀 `v2:`，严格阻止跨账户解密，并兼容旧全局密文解密与按需升级）；定义 `AuthExpiredError`、`ReauthRequiredError`、`UpstreamTransientError`、`IncompleteSyncError` 与 `run_with_reauth` 自动续期中间件。
  - **`sync_worker.py`（异步同步 Worker）**：消费 SQLite `sync_jobs` 队列，执行 `P0 (interactive) > P1 (agent) > P2 (silent 仅按需提权)` 分层调度与双级并发信号量（全局默认 24、单账户课程默认 4），优先使用 `httpx.AsyncClient`（无 `httpx` 时可降级），写回前核验 `(account_id, session_version, connection_revision)` 防旧任务回写；通过 `platforms/adapters.py` 注册 6 平台 `PlatformAdapter`，并由 `deploy/canvas-sync-worker.service` 托管运行。
  - JSON 是 Web、MCP、Agent HTTP 与日历的唯一权威存储。SQLite 工具用于显式迁移与备份恢复，`canvas-sync-worker.service` 默认关闭，由 `CANVAS_SYNC_WORKER_ENABLED` 单独控制。常规刷新使用有界 HTTP 队列及独立的智慧树定时服务。
- **Gunicorn 单 / 多 Worker 安全约束 (`deploy/canvas-dashboard.service`)**：
  - 生产服务采用 Gunicorn `gthread`（通过 `CANVAS_DASHBOARD_WEB_WORKERS` 与 `CANVAS_DASHBOARD_WEB_THREADS` 控制进程和线程数）。
  - Gunicorn 通过 `deploy/gunicorn_conf.py` 在单个 Web 子进程初始化后启动 `agent_refresh`，退出时停止。Waitress 在 `serve.py` 启动同一调度器。每分钟检查一次活跃账号，仅为有未过期、未撤销 v2 令牌的账号调度 HTTP 来源，距上次尝试至少 15 分钟。已断开、需重新登录和正在刷新时跳过，尊重 `next_retry_at`。不依赖打开首页或 Agent 轮询，智慧树仍由独立服务处理。
  - 在 `remote_operations._tasks`、`tongji_oj_client._pending_iam_sessions`、`http_sync` 队列及 `routes/bootstrap._bootstrap_cache` 等单进程内存状态迁入 SQLite（或共享后端）前，**生产主服务必须锁定单 Worker（安全默认 `WORKERS=1`、`THREADS=16`）**；在状态未外部化前开启多 Worker 会导致 202 异步操作轮询 `/api/operations/<token>` 跨进程 404 及 OJ IAM 二次验证失败。
- **自定义标签 (`tag_store.py`)**：
  - 存储位于 `data/users/<username>/custom_tags.json`，采用锁 + 原子写；按 NFKC 折叠键保证名称唯一，支持 10 种深浅主题适配色板（`slate` / `blue` / `indigo` / `emerald` / `amber` / `rose` / `violet` / `teal` / `orange` / `pink`），未指定颜色时自动轮换分配最少使用的色板。
  - 关联 `custom_todos.json` 与 `recurring_todos.json` 的 `tag_id`；删除标签时自动清理关联引用，并通过 `agent_ledger` 记录标签变更。前端将来源芯片、自定义标签芯片与「＋ 标签」入口统一收拢在同一行筛选栏内（单选互斥、再点收回），「自定义」仅统计并筛选未贴标签的手动待办使各胶囊计数之和与「全部」一致；支持输入框 `#标签` 实时联想与筛选态自动归类，点击「＋ 标签」、激活标签编辑按钮/右键、任务行标签胶囊与事项详情页均使用一致的纯色圆点可视化选色与轻量管理交互。
- **外部作业子任务 (`external_subtasks.py`)**：
  - 存储位于 `data/users/<username>/external_subtasks.json`，以 `source:item_id` 为稳定键，采用锁 + 原子写。
  - Agent 汇总事项时，每次查询只为当前账户读取一次子任务，Canvas 先查直接键，未命中时按需读取一次旧编号映射。下一次查询重新读取。
  - 支持 `canvas`、`haoke`、`zhixuemeng`、`zhihuishu`、`ketangpai`、`tongjioj` 6 大平台。各平台 `/api/<platform>/todos` 自动装配本地持久化子任务；提供 `PUT /api/external-subtasks` 供子任务增删改查。前端所有作业均共享子步骤增删改、勾选、改期与展开交互，展开状态仅保留在前端内存。
- **平台同步可信度与元数据 (`sync_credibility.py`, `platform_sync.py`, `routes/bootstrap.py`, `apple_calendar.py`)**：
  - `sync_credibility.py` 是 6 平台同步可信度的唯一真相源：统一定义 6 种显式同步状态（`complete_success` / `complete_empty` / `partial_success` / `transient_failure` / `auth_expired` / `schema_anomaly`）、课程/馈送级范围完整性（`directory_confirmed`、`expected_scope_count`、`confirmed_scopes`、`unconfirmed_scopes`）以及 HTTP 200 登录 HTML/错构响应判定（`classify_http_200_anomaly`、`validate_non_empty_records_schema`）。
  - 前后台通过 `platform_sync.begin_sync_attempt()` 与 `commit_sync_writeback()` 写回。相同 `attempt_seq` 只接受首次提交，旧批次不得覆盖新结果。声明完整时，若提供预期数量，按不同范围 ID 校验覆盖，存在未确认范围或覆盖矛盾则拒绝发布该缓存。部分成功可合并已确认范围，保留未确认内容。非完整态不推进 `last_complete_sync_at`。
  - 首屏为好课和同济 OJ 复用同一份同步状态。同济 OJ 的本地缓存读取、调度和提交遵守先账户锁、后刷新锁的顺序，避免读取触发事务恢复时与刷新线程互相等待。网络抓取在锁外执行。
  - Web（`/api/bootstrap`、`/api/<platform>/todos`）、Agent/MCP（`get_overview`、`list_changes`）与日历（`/api/apple-calendar/subscription`、ICS 的 `X-WR-CALDESC` 和 `DESCRIPTION`）共用可信度判定。缺失缓存与确认空列表分开处理，已连接来源未确认时不显示「全部清零」。首页和 MCP 巡检会对已连接且未确认或已进入 `aging` 的 HTTP 来源尝试补刷。沿用有界队列，按来源冷却 5 分钟，遵守更晚的 `next_retry_at`。入队失败不影响其他来源。
  - MCP 2.5 保留事件游标语义。`has_changes` 只表示事件变化，每轮单独检查 `sync_alerts`。客户端按平台及 `incident_id` 去重，首次降级或转为需登录时提醒，只有该平台 `is_confirmed=true` 才重置。`no_new_attempt_recorded` 表示数据已陈旧且上次尝试记录仍是那次完整同步。`refresh_check` 区分 `triggered`、`already_refreshing`、`dispatch_failed` 和 `skipped_cooldown`，`retry_eligible_at` 给出冷却结束时间，不承诺届时完成。
  - `platform_sync_status.json` 只保存非敏感的连接、刷新、失败与日历资格状态；必须继续使用锁与原子写，并在损坏时 fail-closed。不得写入密码、Token、Cookie 或订阅地址。
  - 日历按各平台记录独立判断导出资格。首次完整同步或重连后完整同步才能启用已记录平台的导出。仅缺少该平台记录时保留旧缓存的兼容行为。断开连接保留缓存，明确清除平台数据则清除该平台缓存、本地状态、子任务和登录数据，保持其他来源独立。
- **日历订阅 (`apple_calendar.py`, `services/workspace.py`)**：综合与分类订阅共用本地投影，作业覆盖六个平台与个人待办，读取订阅不触发上游同步。输出按 UTF-8 字节折行并规范文本换行，保留稳定 UID；通过 `REFRESH-INTERVAL` 与 `X-PUBLISHED-TTL` 建议 15 分钟拉取，实际刷新由日历客户端决定，不承诺实时推送。`create_token` 仅存储 `token_hash` 与 ISO8601 CST `created_at`（绝不保存明文 Token），`GET /api/apple-calendar/subscription` 返回激活状态与创建时间；重新生成或撤销链接会使旧地址失效。
  - 精确截止先换算上海时间，展示为截止分钟之前的一分钟（秒数向下对齐），午夜结束点不占用第二天；原始截止精确到秒写入详情，网页截止、逾期判断与源数据不变。独立的 `DISPLAY VALARM` 在真实截止前一小时触发，使用 UTC 绝对时间，不受一分钟显示时段影响；客户端需允许此订阅的事件提醒。纯日期仍为当天全天，不捏造提醒时刻；课程与有起止时间的日程保留原时段。
- **长期主线 (`project_store.py`)**：
  - v4 主线元数据（名称、一句话目标、可选目标日期、`active`/`paused`/`completed` 状态、`last_progress_at` 与 `last_reviewed_at`）存储于 `data/users/<username>/projects.json`，采用锁 + 原子写；主线步骤统一存放在 `custom_todos.json` 并通过 `track_id` / `track_order` 关联。
  - 首次读取 v1–v3 格式时幂等备份 `projects.json.v3.bak` 并自动迁移至 v4 + `custom_todos.json`（保留原分组前缀、备注、稳定 `uid` 与 `legacy_ref`）。废弃重型二级项目/分组管理页与侧栏独立入口，改为右栏「长期主线」卡片（展示下一步、行内快速添加与「排进日程」）及轻量管理抽屉，同时保留 `/api/projects/*` 兼容路由与 `/api/tracks/*` 主线路由。
  - 迁移在账户锁内按 `legacy_ref` 确认已迁移步骤，再为余下步骤一次预留连续编号，已有编号和编辑内容继续有效。
  - 旧 `track_reviews_fallback.json` 仅用于在 `projects.json` 缺少复盘时间时补读。新复盘只通过 `project_store` 写正式字段。主线列表、详情、改序和状态切换共用存储与投影，兼容路由保留其字段、错误码与已退役操作的 410 响应。
  - 网页优先使用全局待办编号或带创建标识的引用。兼容项目接口把旧编号限定在所属项目内，遇到歧义返回 409。迁移发现文件结构不符合格式时保留原件。
  - 首屏、工作区和 Agent 响应使用 `canonical_ref` 表示可操作的稳定引用，各平台独立待办接口沿用原 `id`。待办归入或移出主线时引用保持稳定，重复待办以原始期次标识，平台引用保留一次来源前缀。旧项目路径、旧双前缀平台链接、日历 UID 和账本 `entity_id` 继续兼容。新变动事件在能够安全定位事项时附加 `canonical_ref`，旧记录可能只提供 `entity_id`。
  - 进行中的主线步骤在已逾期、三天内截止或加星时进入首页待办清单，完成项进入已完成区；任务与主线截止在日历中保持稳定 UID。
- **统一事项与排程 (`action_contract.py`, `workspace_agenda.py`)**：
  - `/api/actions` 和 `/api/agenda` 供网页及 Agent 共用；日程独立保存名称、日期、起止时间、地点和说明。旧日程直接按已保存的字段显示，历史关联与完成记录留在原存储中。
  - `/api/agenda?view=timed` 只计算课程和时段，默认仍包含事项截止及未排程列表。网页完成或撤销单条平台事项时使用写入响应的确认状态更新清单，相关缓存缺项或并发刷新时重新读取该来源。旧平台状态响应兼容，传 `return_item: true` 可附加该事项状态。
  - 创建支持 `request_id` 幂等，更新支持 `expected_updated_at` 冲突检查；`action_fields` 统一校验 `tracking_state`（`active`/`snoozed`/`someday`）、`snooze_until`、`review`、`tag_id` 与 `track_id`；使用各存储层锁和原子写。重复日程以整个系列为编辑单位，已有跳过日期和单次例外继续生效。
  - `/api/custom/todos`、`/api/actions/<ref>` 与 Agent 的个人待办写入共用 JSON 创建及更新事务。入口保留数字 ID 与稳定引用的解析、旧子步骤冲突响应、旧 Agent 请求指纹兼容及账本 actor。
  - 导航分为今日总览、日程与课表、连接与同步、日历订阅、Agent 接入、偏好设置与上手指南。今日总览保留原有天气、统计与主列完整待办清单（支持自定义标签筛选）。右上长期主线卡片展示进行中主线、目标与进度、最多 2 个待办下一步与行内添加；右下「今日日程」同时展示当日课程/时间块与「明日预告」（今日 ≤2 项时直接展开，>2 项时紧凑折叠）。
  - 统一事项集合始终保留全部项目步骤，待办筛选不影响日历未来条目。网页与 Agent 共用待办准入及稳定引用去重。网页周视图只展示课程和个人时间块，以上午、下午、晚上三段显示。
- **原生重复待办 (`recurring_todo_store.py`)**：
  - 存储位于 `data/users/<username>/recurring_todos.json`，采用锁 + 原子写。
  - 支持每周、隔周重复（以首次截止日期确定星期和隔周基准）。
  - 待办清单中每个系列最多展示一条待完成记录：按实际截止排序，取最早未完成且未跳过的单次；该次已逾期或截止距今不超过 7 天时进入清单。今天页只为其中今日截止或已逾期的普通事项显示截止提醒。旧次未完成持续展示旧次，不阻碍后续次数在日程与全量展开中生成；完成或跳过旧次后顺延推选下一次。
  - 议程与 Apple 日历支持范围展开（UID 稳定前缀 `recurring-<series_id>-<orig_date>`），单次修改、跳过、完成与系列管理独立操作。
- **第三方平台特点**：
  - **Canvas**：解析 iCal feed（纯 `date` 保持 `YYYY-MM-DD`，不再转为 `00:00:00+08:00`），缓存于 `canvas_cache.json`；遇 HTTP 401/403 标 `needs_reauth=True`。
  - **好课**：凭据加密存储，`/api/haoke/todos` 缓存优先，通过共享有界执行器异步刷新；课程接口异常或鉴权失败采取 fail-closed（绝不返回空列表覆盖有效缓存）。
  - **智学盟**：使用 `X-Access-Token`（支持可选 `remember_password` 加密记住密码自动续期），默认扫描活跃/当前学期课程，统一 30 天未完成留存。
  - **智慧树**：路由只读缓存/状态；后台通过 `zhihuishu_worker.py --all-users` 定时拉取（默认最多 `ZHIHUISHU_WORKER_MAX_CONCURRENCY=2` 路并发，且当 `LOGIN_MAX_SESSIONS >= 2` 时受 `LOGIN_MAX_SESSIONS - 1` 约束，始终为交互式 noVNC 登录预留 1 个浏览器槽位）；优先尝试 `fetch_assignments_via_api()` 直调 JSON 接口，失效/风控时回退独立 Chromium profile 无头浏览器并保留「已完成」Tab（`remote_status="submitted"`）；支持 noVNC 远程登录窗口，`POST /api/zhihuishu/login-session/complete` 按当前活跃会话完成收尾（保留 `<token>/complete` 路由）。
  - **同济课表**：前端直接打开短时 noVNC 认证窗口；用户完成微信扫码或短信加强认证后，后端通过该窗口的 CDP 读取当前可见课表。只解析渲染中的表格并展开 `rowspan`/`colspan`，失败时保留上次成功缓存，认证结束或过期后删除临时 profile。
  - **课堂派**：凭据加密存储，支持短信验证码与账号密码双模式登录（支持可选 `remember_password` 加密记住密码自动续期）；动态获取当学期有效课程，抓取作业与随堂测验并保留已提交项（映射为 `remote_status="submitted"`，不再丢弃）；使用 `PlatformStateStore` 叠加本地状态。
  - **同济OJ**：凭据与会话加密存储，默认支持同济统一身份认证登录（`Unified_Certification`）并提供平台密码登录回退；仅只读抓取顶层作业列表，将每次作业作为一条待办事项导入，不读取提交记录或按分数判定完成，绝不打开题目详情或提交任何作业。完成与撤销由用户手动操作，沿用稳定作业 ID，并通过独立的 `PlatformStateStore` 叠加本地状态；已关闭但未完成的作业同样走 30 天留存合并，同步与缓存版本更新不得重置本地状态或外部作业子任务。
    生产环境的 OJ 与统一认证 HTTP 会话通过本机专用 VPN 网关；网关不可用时请求失败并保留缓存，不退回公网。网关只允许到 OJ 和统一认证主机的 HTTPS 隧道，使用独立容器和校园 DNS，不改变宿主机路由或其他平台会话。
- **Agent v2（`routes/agent_v2.py`、`agent_auth.py`、`agent_ledger.py`、`services/agent_reminders.py`）**
  - 个人内容可见性同时约束全量查询和增量记录。增量分页只返回可见事件，游标会跨过不可见事件。
  - `list_changes` 默认返回完整结果。开启 `compact` 后仍执行权限过滤、同步可信度判定和重试调度。仅当游标有效、无可见事件、无下一页、无截止提醒、已配置来源全部确认且无需重试时，才返回带 `compact: true` 的精简结果，保留游标、事件列表、变化与分页标记、偏好版本和建档状态。
  - 每轮传入 `include_reminders: true` 时，末页按上海时间、`reminder_minutes` 和当前可见的待办计算 `reminders`。首次检查只覆盖已进入提醒范围且尚未过期的事项。后续检查包括跨过提醒点的事项、刚提前到范围内的作业和到期唤醒的事项。已提交、已完成、已忽略、搁置和仍在暂缓中的事项跳过。个人事项遵守与 `list_tasks` 相同的权限和主线可见性。仅有日期时按自然日展示。平台状态未知、来源未确认或上游已移出时标记 `requires_verification`。
  - 重复待办只检查首页选出的最早待办期次。新建系列时，以及完成、跳过或改期使另一期待办进入清单时，事件用 `new_pending_ref` 标记新期次。巡检按最新状态核对该引用，处理未来期次不会重复提醒当前项。
  - `has_changes` 只反映账本事件。提醒按需生成，独立于事件分页，不写入共享账本。每个客户端原样续用自己的游标。免打扰区间含起点、不含终点，两端相等代表全天可提醒。免打扰和翻页期间保留上次提醒进度，首次巡检则保留起始时间。恢复后按最新状态核对，已过截止的提醒标记 `past_due`。客户端按事项引用和有效截止合并本轮消息，处理成功后保存游标。重试旧游标可能再次收到同一提醒。
  - 同一平台事项的提交状态变化通过 `list_changes` 返回。仅状态变化或同时修改详情时，`assignment_changed` 携带 `old_remote_status` 和 `remote_status`。若同时改期，这对字段只随 `deadline_changed` 返回一次。首次快照和未记录过状态的旧条目先建立基线。`unknown` 表示无法确认，不能据此判定已交或待交。本地勾选、忽略及列表移出均不代表平台提交。助手按游标读完各页后，以 `canonical_ref` 合并同一作业的变化。
  - `/mcp` 使用 Streamable HTTP。直连客户端可用 `/api/agent/v2/tools/<name>`。两者共用同一组工具、Bearer 鉴权和账户隔离，并按连接权限档位控制可见与可调用工具。
  - v2 连接支持三档权限：`read`（`read`，仅查看）、`academic_collaborate`（`read` + `academic_write`，可调 `update_assignment` 标记 6 平台作业完成/忽略/备注）、`full_collaborate`（`read` + `academic_write` + `write`，默认包含个人工作区读写，开放 `upsert_schedule` / `delete_schedule`、`create_task` / `update_task` / `delete_task`、`manage_track` 与 `manage_tag`）。首次成功读取时在同一锁内标记连接为已验证，多连接互不踢线、各自独立撤销。
  - `agent_preferences.json` 保存提醒规则、课程关注度、免打扰、习惯与 `include_personal`（仅控制 `read` 与 `academic_collaborate` 对个人待办/日程的只读可见性）。工具层不再维护固定 `daily_briefing` 模板，改用 `get_overview` 返回的客观时间信号（`days_since_review`、`days_overdue`、`days_since_progress`、`surfaced_from_snooze`）、`review_and_triage` Prompt 与内置 Routing Harness 规则；`upsert_schedule` 返回与课表及已有日程的 `conflicts`，`manage_track` 在进行中主线 > 5 条时返回 `soft_limit_warning`。
  - `agent_changes.json`（`agent_ledger.py`）覆盖 `platform_assignment`、`custom_todo`、`recurring_todo`、`track`、`tag`、`schedule_item`、`timetable` 与 `preferences` 全实体变动（上限 `MAX_EVENTS=512`），并通过 `canonical_entity_id()` 统一全端 `entity_id`；大体积 6 平台快照已拆离至 `agent_snapshots.json`（兼容读取旧文件内嵌快照并在写入时平滑分离）。每条事件均记录 `actor`（如 `web`、`system`、`agent:<token_id>`）以便增量同步与客户端防回声，快照同时保留 `item_type` 与 `remote_status`。平台快照对比对失败和空列表保留最近可信快照，两次非空成功同步均缺项才记录移出；过期游标要求重新读取概览。
