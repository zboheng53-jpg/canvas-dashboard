# 开发、验收与发布

本文是日常流程入口；协作规则见 `AGENTS.md`，模块与业务约束见 `module-contracts.md`，运行拓扑见 `architecture.md`，生产操作以 `operations.md` 为准。

## 1. 明确结果并复现

新增功能的范围见[启枢产品定位与范围](product-direction.md)。

从用户描述整理「当前现象 → 预期行为 → 验收步骤」，简单修改用会话说明即可，无需另建计划文件。先看 `git status` 和相关入口，保留用户已有改动；开发使用 `codex/` 分支。遇到问题先建立可复现案例，再修改；只询问无法从代码或可逆默认值解决的关键缺口。

### 一个人与多个 AI 的分工

用户决定目标、优先级和实质性产品取舍；AI 负责实现、验证和已授权范围内的交付。日常不要求 PR、第二个审批者、代码所有者审批或形式化审查记录。独立审查用于有具体风险的复杂变更；简单修复不自动扩成多代理任务。

**同一工作区只允许一个写入者。** 不同分支在同一目录里仍会共享文件，无法隔离 AI。存在另一个正在修改文件的任务时，新任务使用独立 worktree；串行的小任务可继续使用现有功能分支，不必每次创建工作树。

优先使用宿主提供的 worktree 工具；其他工具可用标准 Git，例如从已集成的 main 开始：

```powershell
git worktree add .worktrees/feature-x -b codex/feature-x main
cd .worktrees/feature-x
.\scripts\test.ps1 -ChangedOnly -Workers 2
.\scripts\dev.ps1 -Preview -Port 5001
```

worktree 不会复制未提交修改；有未合入依赖时明确指定其提交作为基线，不能假定文件已经带过去。已有混合改动先保持原位、按文件归属处理，不用 stash/reset/clean 或切分支替别的任务收拾工作区。只暂存自己的文件，避免 `git add -A` 将别的 AI 未完成工作带入提交。托管 worktree 用宿主归档功能回收；保留需要的证据后再清理。

`dev.ps1` 与 `test.ps1` 优先使用当前 worktree 的 `.venv`；不存在且两份 requirements 文件与主工作区一致时，自动复用主工作区已安装的包。源码、构建产物、测试结果和预览数据仍属于各自工作区。并行期间不向借用的环境安装/升级包；修改依赖的任务创建自己的 `.venv`。不复制或链接主目录的真实 `data/`。多个预览使用不同端口，多个定向测试按需用 1–2 worker，避免每个 AI 都开满 4 worker 跑全量。

**同一批交付由一个交付者收尾。** 各任务返回分支/提交、改动范围、已做验证和限制即可，不再生成专用交接报告。交付者按依赖顺序汇总，只在最终集成版本跑一次充分验证，再执行已授权的推送与部署。其他任务可继续在各自 worktree 开发，不改交付者正在验证的目录。无需新增中央调度服务、人工签字表或重复口头批准。

## 2. 选择本地环境

```powershell
# 使用现有本地账户数据；连接第三方平台时使用此模式
.\scripts\dev.ps1

# 日常 UI / 交互验收优先使用独立示例数据
.\scripts\dev.ps1 -Preview -Scenario normal
.\scripts\dev.ps1 -Preview -Scenario empty
.\scripts\dev.ps1 -Preview -Scenario dense
```

打开 http://127.0.0.1:5000/preview-login 自动进入示例账户。`normal` 包含待办、项目、独立日程和重复日程，并模拟一次截止提前、新增作业与资料。`empty` 用于空状态。`dense` 增加 30 条长标题待办（含逾期和未来日期）及 12 条当天项目计划。日期相对启动当天生成。每次启动创建新的系统临时目录，不覆盖上一次预览。输出会给出该目录。需要保留手动操作状态时可运行以下命令。

```powershell
.\.venv\Scripts\python.exe scripts/preview_action_workspace.py --scenario dense --data-dir <上次输出的目录>
```

只允许复用带正确前缀、场景相符的临时目录。跨日复用保留原始日期；需要今天的场景时重新启动新的预览。端口被占用时先确认已有服务来源，不随意停止进程；可加 `-Port 5001`。统一默认验收地址仍为 5000。

预览使用真实 Flask 页面与存储，天气和节假日为离线示例；它不证明第三方认证、实际同步或生产连接正常。不要在预览账户输入真实凭据。静态设计预览另见 `frontend/README.md`，不能替代真实 API 验收。

`CANVAS_DASHBOARD_DATA_DIR` 是统一数据目录覆盖项，必须在导入应用前设置；不设置时仍使用项目 `data/`。测试自动覆盖为临时目录，预览也在导入前设置；会话密钥、平台加密密钥、浏览器 profile、worker 锁与日志均遵循该目录。它不执行迁移或复制现有数据。

## 3. 两个验证时机，不叠加套件

开发中用能复现问题的最小测试；准备交付时，对最终改动运行一次足够的验证。`quick → ui → acceptance → all` 不是必走的流水线，完整回归已覆盖的检查不再重复。

| 目的 | 命令 | 说明 |
| --- | --- | --- |
| 复现与迭代 | `.\scripts\test.ps1 -PytestArgs tests/test_projects.py` | 指定文件或用例 |
| 未提交改动 | `.\scripts\test.ps1 -ChangedOnly` | 模块映射优先；无改动正常退出，不偷偷改测上次提交 |
| 整个分支改动 | `.\scripts\test.ps1 -BaseRef origin/main` | merge-base 到当前工作区，包含已提交、暂存、未暂存与未追踪文件；本地 origin/main 需按需更新 |
| 交付前：前端 | `.\scripts\test.ps1 -Suite ui` | 浏览器交互、布局与静态规则；有明确覆盖时也可指定受影响的浏览器文件 |
| 交付前：跨模块或安全边界 | `.\scripts\test.ps1 -Suite acceptance` | 账户、隔离、并发、接口与浏览器集成；平台内部修改可用对应模块测试 |
| 发布验证或广泛改动 | `.\scripts\test.ps1` | 一次完整回归，替代上述重叠套件 |
| 查看选择 | `.\scripts\test.ps1 -ChangedOnly -List` | 只收集，不算通过 |

`-ChangedOnly` 是快速反馈，不承诺动态依赖的完整覆盖：CSS 先跑静态规则，JS/模板走 UI，已映射后端模块先跑对应测试；账户/存储核心保留 acceptance，未知或删除路径保守全量。共享夹具、依赖、CI 改动跑全量。映射唯一实现为 `scripts/recommend_tests.py`；发现跨模块影响时主动补充对应测试，不靠继续增加文档门禁解决。

`-PytestArgs` 显式覆盖自动选择；与 `-Suite` 同用取交集。PowerShell 多参数用数组：`.\scripts\test.ps1 -PytestArgs @('tests/test_projects.py', '-q')`。默认 4 worker、`--dist loadfile`，可用 `-Workers` 或 `CANVAS_TEST_WORKERS` 调整；缺 xdist 会提示并串行。`-Suite quick` 是全部非浏览器测试，默认首个失败停止，不是固定秒数的快速检查。

既有本机基线约 3 分钟全量，不能外推为 CI 承诺。看本次实际时长和最慢用例；不为追求“绿色”自动重试失败测试，不为少跑测试删除有效行为断言。新测试优先复现故障、验证接口或用户行为，避免只断言脚本中出现某段文本。墙钟性能预算用例标记 `perf_budget`，仅在 GitHub Actions CI 跳过（共享 runner 时序不可靠），本机仍强制执行。

### 环境与证据

首次安装在项目 `.venv` 中执行 `python -m pip install -r requirements-dev.txt` 和 `python -m playwright install chromium`。需要解释器路径时用 `$Python = & .\scripts\resolve-python.ps1`，再用 `& $Python scripts/check_test_env.py` 等命令；它只定位环境，不安装包。正常开发不反复运行环境诊断，只有解释器、权限、临时目录或浏览器异常才用 `scripts/check_test_env.py`。

测试和预览在导入应用前隔离数据目录，不接触真实账户。浏览器测试复用 `tests/conftest.py` 的 `live_app`、`browser` 和 `FIXED_NOW`；特殊日期用 `@pytest.mark.now(...)`。失败保留截图和最终 DOM，通过不录制；截图生成不等于视觉验收。真实第三方认证和同步仍需对应环境验证。

`test-results/<时间-随机标识>/` 保存 `run.json`、JUnit、日志与失败浏览器证据。schema 2 记录完整执行标记、运行前后提交/工作区状态和 Python/包版本/相关环境变量指纹；pytest 开始前写入未完成记录，中断不会伪装成成功。只有标准完整调用（无 `-List`、自动筛选、自定义 pytest 参数、`PYTEST_ADDOPTS` 或 `PYTEST_PLUGINS`）、始终干净且提交未变、环境一致、退出码与 JUnit 均通过，才可用于发布。指纹仅保存摘要，不记录环境变量原文。

这是可信本机的防误用检查，不是抵抗篡改的签名证明。脏工作区测试仍有诊断价值，但不能代表已提交发布版本。相同提交最新一次完整运行失败或中断时，不能采用更早成功结果；修复后重跑。旧格式证据保留供排错，不作为发布免重跑凭据。

自动轮转复用 `scripts/clean_test_artifacts.py`，只读运行元数据，不再每次递归统计所有产物大小。保护当前/最新轮次，保留最近 10 次成功、30 次失败及全部无法判断的轮次；手动清理默认 dry-run。只清理严格命名且确认位于 `test-results/` 下的目录，跳过链接。旧 ACL 异常残留不属于本次变更；搜索优先指定源码目录或用 `git ls-files`，不反复遍历运行数据和产物。

## 4. 按结果类型验收

UI/交互修改先由执行者实际核验隔离预览，再给出地址、2–5 个操作及预期结果，方便用户查看。只有用户要求验收后继续、存在关键产品分歧，或动作尚未获授权时，才等待用户决定；已经授权的交付不因每次 UI 修改追加一次批准。已确认过的相同结果不重复询问。纯后端、测试、规范与交付工具改动以自动化和可审查差异验收，不强制启动 UI，也不机械地追加一轮“用户批准”。用户已授权完整交付时沿用授权；仅新出现的实质性不可逆动作或未解决的关键分歧需要确认。

说明实际改动、检查结果和剩余限制即可。小任务不用计划文件、额外审计报告、反复截图或多模型评审；审查聚焦数据边界、回归风险与行为正确性。行为变化只同步负责该约定的当前文档，历史计划不作为门禁。

## 5. 本地集成与发布

日常仍以本地检查作为交付证据。`.github/workflows/deploy.yml` 在 PR 和 `main` 推送时运行完整测试；`main` 上测试通过后进入 `production` 环境部署。`.github/workflows/verify.yml` 保留为手动 `workflow_dispatch`，用于验证干净安装环境、排查“本机正常”或依赖更新。工作流只有 `contents: read`，部署密钥只放在 `production` 环境 secret，固定 Actions 提交，复用依赖缓存、取消过时测试运行、保留 14 天证据。部署准备与安全模型见 [GitHub Actions 部署](github-deploy.md)。

main 受分支保护：协作者经 PR 合入，至少一次批准，触及 `deploy/`、`.github/`、`.agents/` 时还需要所有者 review；`production` 环境只允许 `main`。发布证据来自同一次运行里对同一提交执行的完整测试，不能把用户没看过的任意 JSON 或未实际运行的 CI 配置当成功证明。

仅在任务包含合并/推送/发布时继续对应动作。保持短期功能分支，允许时优先 fast-forward 保留已测试提交；合并冲突或新提交改变内容则重新验证最终版本。正常发布由 PR 合入 `main` 后自动执行；Actions 不可用或需要完整离机备份演练时，才使用本地回退入口（需要 `ubuntu` 账号）：

```powershell
.\.agents\skills\deploy-canvas-dashboard\scripts\deploy.ps1
```

本地脚本自动执行：

1. 要求干净 main（包括未追踪源码），与实时远端 main 一致，固定发布提交。
2. 默认核验并复用本机该提交的完整测试证据；没有有效证据就运行一次全量，再核验证据。`-ForceLocalRegression` 强制重跑；兼容的 `-SkipLocalRegression` 表示必须有有效证据，绝不是关闭门禁。
3. 编译 tracked Python、加密备份、下载校验与隔离恢复演练；再次检查源码及远端没有改变。
4. 打包固定提交，通过固定 SSH 主机密钥上传；原子激活、服务与健康检查、失败回滚仍由服务器安装器负责。

传输和只读探测可重试；**激活不自动重试**。SSH 中断不能证明服务端未执行，先按 `docs/operations.md` 查实际活动版本和状态，避免重复解包、重启或覆盖回滚关系。自动部署路径每次在服务器创建加密快照，离机备份下载与恢复演练按 `docs/github-deploy.md` 定期执行。日常发布不再执行旧应用退役脚本；退役是独立运维动作。

按当前规模，保持“本地迭代验证 → PR 合入 main → Actions 对同一提交全量测试 → release 级发布”。不引入制品仓库、远端签名或人工审批链；跨平台依赖锁定仍有价值，但不能把 Windows 的 `pip freeze` 直接当生产 Linux 锁文件；调整生产依赖应在对应平台解析并验证。只有实际出现多机发布、本机环境无法维护或发布构建成为瓶颈时，再扩展 CI 构建与制品推广。备份/恢复演练与最终健康检查继续保留。

## 功能定位索引

| 功能 | 前端入口 | 后端与存储 | 优先检查 |
| --- | --- | --- | --- |
| 首屏聚合与核心 I/O | `bootstrap.js` | `routes/bootstrap.py`、`storage.py`、`auth.py`、`capacity_guard.py`、`runtime_metrics.py` | `test_bootstrap_api.py`、`test_phase1_core_io.py` |
| 时间与任务状态引擎 | `features/schedule.js`、`features/todos.js` | `time_semantics.py`、`task_state.py`、`platform_state.py`、`recurring_todo_store.py` | `test_time_semantics.py`、`test_unified_task_state.py`、`test_todo_deadlines.py` |
| 待办 | `features/todos.js`、`dashboard/_overview.html` | `routes/planning.py`、`services/workspace.py`、`platform_state.py`、`tag_store.py` | `test_custom_todo_subtasks.py`、`test_custom_tags.py`、`test_task_tracking.py`、`test_platform_state.py`、`test_frontend_playwright.py` |
| 长期主线 | `projects.js`、`dashboard/_long_term_projects.html`、`_projects.html` | `routes/planning.py`、`services/workspace.py`、`project_store.py` | `test_projects.py`、`test_project_todos.py`、`test_project_focus_browser.py` |
| 事项与排程 | `features/workspace.js`、`features/schedule.js` | `action_contract.py`、`workspace_agenda.py`、`schedule_store.py` | `test_action_workspace.py`、`test_schedule.py`、`test_workspace_layout.py` |
| 账户、SQLite 与迁移 | 设置、认证模板 | `auth.py`、`user_paths.py`、`storage.py`、`db.py`、`scripts/migrate_to_sqlite.py` | `test_account_lifecycle.py`、`test_p0_safety.py`、`test_concurrent_writes.py`、`test_sqlite_migration.py` |
| 平台同步与凭据保险库 | `features/connections.js`、`features/integrations.js` | 各平台 client/store/worker、`platforms/`、`platform_http.py`、`platform_sync.py`、`credential_vault.py`、`sync_worker.py`、`remote_operations.py` | 对应平台测试、`test_session_and_platform_sync.py`、`test_phase3_platform_adapters.py`、`test_phase3_vault_and_worker.py`、`test_phase3_ui_reauth_and_filter.py` |
| Agent | `features/agent.js`、`dashboard/_agent.html` | `routes/agent_v2.py`、`services/agent_reminders.py`、`agent_auth.py`、`agent_ledger.py` | `test_agent_auth.py`、`test_agent_v2.py`、`test_agent_reminders.py`、`test_unified_task_state.py` |
| 新手与公开展示 | `dashboard/_guide.html`、`_auth_landing_showcase.html` | `app.py`、`login_capacity.py`、`settings.py` | `test_release_onboarding.py`、`test_login_capacity.py` |
| 样式与响应式 | `frontend/assets/css/` | `frontend/DESIGN_SYSTEM.md` | `test_control_components.py`、`test_visual_regression.py` |
| 开发、部署与灾备 | `scripts/dev.ps1`、`scripts/test.ps1` | `scripts/check_release.py`、`scripts/check_test_env.py`、`scripts/clean_test_artifacts.py`、`scripts/recommend_tests.py`、`scripts/backup_data.py`、`scripts/migrate_to_sqlite.py`、`deploy/`、部署 skill 脚本 | `test_development_workflow.py`、`test_scripts.py`、`test_deploy_configs.py`、`test_github_deploy.py`、`test_backup_data.py` |

表内 JS 路径相对 `frontend/assets/js/`，测试路径相对 `tests/`。变更行为时同步负责该约定的当前文档；历史计划保留，不作为新任务清单。

右上角刷新图标统一跟随本地查询、各平台请求和实际后台任务：任一仍在进行时持续旋转，不显示更新文案；全部结束后，成功不提示，确认失败时仅在图标旁按当前可见平台汇总「N 处连接失败」「N 处未同步」，点击可进入连接与同步查看原因。未配置、主动断开或仅缓存过期不计为确认失败，成功重试后清除错误提示。连接管理页使用同一份状态，不根据卡片文案猜测失败，也不提前报告同步完成。

同济 OJ 的 todos 接口只读取本地投影；`cache_only=1` 不启动同步，普通读取在缓存过期或缺失时启动后台同步，`refresh=1` 请求强制后台同步。所有请求立即返回缓存和 `sync.refreshing`，上游网络请求不占用 Waitress 请求线程。每账户最多一个同步任务，浏览器在同步中每 2 秒读取缓存，完成后停止轮询并自动更新列表；断开、清除或重新登录会使旧任务失效，禁止旧任务恢复凭据或缓存。等待与失败期间均保留已有作业，不另设 OJ 更新横幅。恢复的 Cookie 绑定 OJ 域名，续期后保存最新会话；顶层列表连接超时 8 秒，读取超时默认 45 秒（`TONGJIOJ_READ_TIMEOUT_SECONDS` 可覆盖），网络超时或临时网关错误最多重试一次，最终失败才记录失败状态。选定课程不绕过新鲜缓存，配置接口只读取已保存的课程；更新成功后课程选择框同步更新。共享 `live_app` 支持 `@pytest.mark.waitress`，以真实 WSGI 线程池验证上游挂起时刷新去重、普通请求可用及自动更新；真实平台网络耗时需在实际连接环境验证。

同济 OJ 只抓取顶层作业列表，不读取最终提交记录，也不按提交次数或分数推断完成；完成与撤销完成均由用户手动操作。继续使用原有 `tjoj_<assignment_id>` 标识及独立的 `tongjioj_state.json` 和外部子任务记录，刷新不重置勾选、撤销、隐藏、标红、删除、标题／截止时间覆盖或子任务。缓存版本 3 更新只让旧缓存过期并触发后台同步，等待和失败时仍显示旧投影，不删除本地状态；过去被最终提交记录过滤且没有手动完成的开放作业，会在成功同步后重新出现。

好课的 `sync.refreshing` 反映实际后台任务，而非缓存是否过期。`cache_only=1` 只读取投影，不重启失败的同步；浏览器每 2 秒轮询至任务结束，`refresh=1` 可强制刷新现有缓存。

Canvas、好课、智学盟、课堂派和同济 OJ 的冷缓存也立即返回 pending/refreshing，共用 `http_sync.py` 的有界执行器（`HTTP_SYNC_MAX_WORKERS=6`、`HTTP_SYNC_MAX_JOBS=96`；任务上限包括排队和运行）。按 `(username, platform, job_type)` 去重，平台内部按顺序抓取。发布缓存和错误状态前复核账户不可变身份及连接版本，断开后重连不会接收旧任务结果。浏览器隐藏时暂停缓存轮询和周期刷新，回前台按需恢复；轮询使用 `cache_only=1`，失败结束后不重新发起同步。

第三方短信、验证码、登录及临时浏览器启动／读取通过 `remote_operations.py` 物理隔离的交互泳道线程池（`interactive_lane`，默认 16 线程，与 `http_sync.py` 6 线程后台刷新池解耦）提交异步操作，原接口返回 202 与 `status_url`，`GET /api/operations/<token>` 只供原账户身份读取。网页 `csrf.js` 等待任务结果，接口本身不占着 Web 请求线程等外网。队列满或同类任务已有返回带 Retry-After 的 429。生产 Gunicorn 主服务在进程内异步任务表与 IAM 会话未外部化前默认锁定单 Worker 多线程（`--workers 1 --threads 16`），防止 `/api/operations/<token>` 跨进程 404。天气也采用缓存优先；节假日只读本地缓存，普通页面不再通过 CDP 创建浏览器标签。旧 `POST /api/schedule/refresh` 返回 410，不接收密码或启动浏览器。

普通请求绑定不可变账户身份，读取不持有账户独占锁；`storage.py` 的关键写入短暂获取账户锁并复核身份，锁顺序为账户锁后文件锁。删除、身份变化仍在账户锁中完成。跨模块验证包括旧后台任务遇到删除重注册不回写，以及同用户慢请求期间本地接口正常响应。

平台 GET 列表不再自动删除过期隐藏项。日期解析将无时区校园时间按上海时区处理，纯日期表示当天结束；过期判断使用本地覆盖后的有效截止。Canvas 新稳定 ID 区分 assignment/calendar_event，迁移包含本地状态、覆盖、子任务和排程引用；旧 ID 歧义保留原数据并记录诊断，不自动猜归属。

完成后的待办进入已完成区并可撤销。平台作业的最小快照保存在独立状态文件，供上游列表移出后显示及撤销。尚未完成的逾期事项继续保留和标识。

待办清单的分组与标色只有一套规则，与事项来自哪个平台无关：常规活跃事项固定按「已逾期 → 今天 → 近三天（明天至第三天）→ 以后 → 无日期」排列，不设「明天」「此前未完成」分段；其后依次折叠展示「已完成」、「已忽略」与「暂缓与搁置」（`snoozed` 且 `snooze_until` 晚于今天，或 `someday`）。截止日期始终是同一枚胶囊标签（淡底色 + 圆角），只换字色与底色深浅：逾期与今天红色，3 天内（含今天之后第 1–3 天）截止黄色，其余灰蓝；行底色只区分逾期（红底）与今天（白底），近三天不铺黄底。分组与颜色共用同一个有效截止判断。

静态资源以 `frontend/assets/css`、`js` 为源；`scripts/build_assets.py` 展开分层 CSS import 并生成内容指纹与 manifest 到忽略的 `frontend/assets/built/`。开发启动和发布安装会构建。直接运行 app 或导出预览前若修改了 CSS/JS，应先运行构建脚本并重启进程，使加载的 manifest 与源码一致。源文件结构和普通脚本依赖顺序不变。

Agent v2 的连接支持 `read`（仅查看）、`academic_collaborate`（学业轻协作）与 `full_collaborate`（全协作）三档权限；旧版 `/api/agent/v1/*` 与独立 Skill 下载包已移除。测试需要写入时应显式申请对应档位；名称、单凭据撤销与服务端权限检查由 `agent_auth.py` / `routes/agent_v2.py` 维护，只写客户端提示不能代替服务端拒绝。

## 长期主线与 Agent v2 的当前交互

今日总览主列保留普通事项的待办清单（按逾期、今天、近三天、以后、无日期分桶，底部依次折叠「已完成」「已忽略」与「暂缓与搁置」，支持来源/自定义标签单行筛选及内容类型筛选）；右侧上方是轻量化「长期主线」卡片（展示进行中主线、目标与进度、最多 2 个待办下一步、行内快速添加与「排进日程」快捷按钮，点击标题或管理入口打开轻量管理抽屉，不设独立侧栏项目页），右下是包含当日安排与「明日预告」的时间线。

`project_store.py` v4 只保存轻量主线容器与元数据，步骤实体统一存入 `custom_todos.json` 并通过 `track_id` 关联（自动从 v1–v3 迁移并保留 `projects.json.v3.bak`）。`/api/projects/todos` 以真实截止和星标判断进行中主线任务是否进入首页；统一事项保留主线内所有任务，日历订阅使用实际截止并保留稳定 UID。日程时间块继续独立于主线和待办状态。

Agent v2 接入使用 `/mcp` 或 `/api/agent/v2/tools/<name>`。全协作工具包含日程时间块（`upsert_schedule` 返回课表与日程重叠 `conflicts`）、待办/跟踪状态（`create_task`/`update_task`/`delete_task`）、主线（`manage_track`，进行中 > 5 条返回 `soft_limit_warning`）和自定义标签（`manage_tag`）；`agent_ledger.py` 为全部实体变更记录 `actor` 以支持客户端防回声，取消固定 `daily_briefing` 模板改以客观时间信号和 `review_and_triage` Prompt 协助复核。本地测试覆盖标签、跟踪状态、三档权限、全实体账本、偏好保存与浏览器联调（`test_custom_tags.py`、`test_task_tracking.py`、`test_agent_v2.py`、`test_projects.py`、`test_frontend_playwright.py`）。

normal 预览含星标任务、历史计划备注和已完成任务；dense 验证列表可达性；empty 验证空态。定向回归包括 `test_projects.py`、`test_agent_v2.py` 和对应浏览器用例。
