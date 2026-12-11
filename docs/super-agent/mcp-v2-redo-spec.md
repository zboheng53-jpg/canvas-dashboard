# Canvas Dashboard `codex/mcp-v2` 核查结论与重做方案

> **核查范围（只读）**：`C:\DesktopFiles\canvas-dashboard\.worktrees\mcp-v2`（提交 `41bfbc3` + `f84de00`）  
> **核查结论**：前半段「事项逻辑简化」（日程解绑、长期项目变轻文件夹、去 `planned_on/missed_plan`、统一完成可撤销）主体已落地；但 **1. MCP / Agent 接入完全理解偏了**，且 **2. 深色模式的配色存在明显的刺眼亮红与发脏墨绿问题**。

---

## 一、问题诊断：为什么现在的 MCP 被理解偏了？

对照 `routes/agent_v2.py`、`agent_ledger.py`、`agent_auth.py`、`_agent.html`、`agent.js`，主要有 **6 处严重跑偏**：

1. **「给 AI 一个口令就能用、Skill 与 MCP 合体」做反了，反而更像程序员接口**
   - `_agent.html` 和 `agent.js` 点「复制连接信息」只吐出 3 行生硬的程序员头信息：
     `MCP: .../mcp` / `Agent API: .../api/agent/v2/tools` / `Authorization: Bearer ...`
   - 致命问题：**`.../api/agent/v2/tools` 本身访问直接 404**，根本没有提供自发现说明书！把这 3 行发给 Muse 后，Muse 不知道下面有哪些工具名、参数长什么样、怎么轮询、怎么静默、怎么遵守免打扰和重点课。
2. **奇葩的“单活踢人”机制：连第二个 AI 会把第一个直接踢掉线**
   - `agent_auth.py` 的 `verify_v2_token` 写死：新生成的 v2 Token 第一次读取成功后，会**立刻吊销账户下所有其他 Token**！
   - 后果：无法同时连 Muse ＋ 未来的同济 DSH（或 Dot / 另一台设备），连一个踢一个。
3. **`/mcp` 手搓了一套非标准且过严的校验，真实 PA 连接极易报错**
   - `routes/agent_v2.py` 里 `GET /mcp` 直接返回 `405`；还凭空加了一套 `"2026-07-28"` + `server/discover` + 强制 `Mcp-Method` / `Mcp-Name` 头的校验；且 `Accept`、`Origin`、通知消息格式稍不合它意就 400/403/406 拒接。
   - 只有最裸的 `tools`，没有任何 `ToolAnnotations`、`Resources` 和 `Prompts`（而 `Prompts` / 自发现引导恰恰是把 Skill 规矩内嵌进连接里的关键）。
4. **「变动小账本」漏记了最关键的本地变动，`get_overview` 会丢作业、乱报过期**
   - `agent_ledger.py` **完全没记录你在网页勾完成 / 忽略 / 记备注**，也**没记录你修改了个人约定**！你在网页刚勾完作业，Muse 轮询 `list_changes` 根本不知道，照样弹 Bark 催你；
   - `list_changes` 返回里**没有带最新的个人约定**（或其版本号），Muse 定时只轮询 `list_changes` 时，你在网页改了免打扰时段、改了重点课，Muse 压根不知道；
   - `get_overview` 把**没填截止日期的作业直接滤丢了**（`routes/agent_v2.py` 第 138 行），且写死“超过 1 小时未刷新即 `stale`”（第 236 行），导致智慧树等平台常年被误报过期。
5. **「个人约定」做成工程师表单，细节反直觉**
   - “截止前提醒”让用户自己填 **0~10080 分钟**（谁会心算 3 天 = 4320 分钟？）；
   - “课程关注度”藏在一个不起眼的折叠框里；
   - `update_assignment` 强塞了一个多余的 `user_requested: true` 必填参数，徒增 AI 调用报错率；且所有连接强绑同一个全局权限开关，不能给不同 AI 分别设只读/轻协作。
6. **缺少“立刻刷新一下”的能力**
   - 目前只能干等 15 分钟后台刷新，用户对 Muse 说“现在立刻帮我查下 Canvas 有没有刚发的新作业”时，AI 没法触发一次受控刷新。

---

## 二、MCP 重做方案（真正贴合 Muse 等 24h PA ＋ 未来 DSH）

### 2.1 用户侧体验重做（`_agent.html` ＋ `agent.js`）
1. **个人约定表单彻底人话化**：
   - **截止前提醒**：改为直觉下拉选项（提前 2 小时 / 6 小时 / 1 天 / 2 天 / 3 天 / 自定义小时），不再让人填分钟；
   - **每日简报 & 免打扰时段**：清晰分段展示，带自然语言预览（例如“每天 08:00 简报，23:00–07:00 非紧急免打扰”）；
   - **课程关注度**：直接平铺为紧凑课程标签行（核心 / 正常 / 少打扰三段点选），不再藏进无标题折叠框；
   - **一句个人习惯**：给出清晰占位示例（“如：工作日只提醒当天截止，实验报告周末集中写”）；
   - **网页手记联动开关**：默认关闭，勾选后只读给 AI 看你在网页手记的待办、重复待办和个人日程。
2. **多连接共存，不再“连新踢旧”**：
   - 支持给每个 AI 助手单独发一个命名连接（如“Muse”“同济 DSH”），每个连接可独立选 **只读** 或 **轻协作**，独立撤销、互不踢掉线；去掉反人类的 `v2_cutover` 一刀切吊销逻辑。
3. **真正做到「一键复制一句话连接卡，丢给 AI 就能用」**：
   - 点「生成并复制连接卡」后，复制出来的不是 3 行冷冰冰的 Header，而是**一段可以直接粘给 Muse / 任意 24h PA 的完整自然语言连接卡**（内含自发现连接说明地址、在线 MCP 地址、Bearer Token，以及一句清晰指令：“请先读取连接说明完成接入，按里面的个人约定与我配合，并按需开启定时静默巡检”）。
   - 同时在折叠区保留原始「MCP 地址 ＋ Bearer Token」供原生 MCP 配置框直接填入（如未来 DSH 插件或配置界面）。

### 2.2 服务端与协议重做（`routes/agent_v2.py` ＋ `agent_ledger.py` ＋ `agent_auth.py`）
1. **双入口同底座（MCP ＋ 自发现 HTTP 指南完全一致）**：
   - **自发现连接说明（`GET /api/agent/v2/guide` & `GET /api/agent/v2/tools`）**：带 Bearer Token 访问直接返回完整的**内置 Skill 说明书 ＋ 全部工具目录与参数示例 ＋ 当前用户个人约定 ＋ Muse 定时轮询最佳实践**！让任何走 HTTP API 的 24h PA 读一次就全懂，彻底消灭 404 和“AI 不知道怎么用”。
   - **标准干净的在线 MCP（`/mcp`）**：
     - 严格遵循标准 JSON-RPC 2.0 / Streamable HTTP 规范（支持 `2025-11-25` / `2025-06-18` / `2025-03-26` / `2024-11-05`），删掉奇怪的 `"2026-07-28"` / `server/discover` / 强制 `Mcp-Method` 校验；
     - 正确处理 `notifications/*`（兼容无 `id` 或 `id: null`）和标准 `Accept` 头；
     - 补齐 MCP 原生 `ToolAnnotations`（`readOnlyHint` / `idempotentHint` / `destructiveHint`）、只读 `Resources`（`canvas://overview`、`canvas://preferences`、`canvas://health`）和 `Prompts`（`daily_briefing`、`poll_changes_workflow`），真正把 Skill 规矩融合进 MCP 协议里。
2. **修全「变动小账本」（`agent_ledger.py`）**：
   - 补齐 **网页本地状态变化事件**（`assignment_completed` / `assignment_reopened` / `assignment_ignored` / `assignment_note_updated`），在网页勾选完作业后，Muse 下次轮询立刻知道你已做完，不再误弹 Bark；
   - 补齐 **个人约定变更事件**（`preferences_updated`），且 `list_changes` 响应中自带 `preferences_version` 与精简提醒策略（免打扰时段、提醒提前量），用户在网页改了习惯，Muse 轮询立刻自动生效；
   - 修复 `assignment_changed` 缺 `due_at` 问题。
3. **修全 6+1 个极简工具的行为细节**：
   - `get_overview`：明确分桶返回 **已逾期 / 今日截止 / 未来 N 天 / 无截止日期（不再静默丢弃！）** + 今日课表 + 平台健康度 + 个人约定 + `cursor`；
   - 平台过期阈值按平台特性分级（HTTP 平台 > 2 小时算 `aging`、> 6 小时算 `stale`；智慧树 > 12 小时算 `aging`、> 24 小时算 `stale`，不再 1 小时就疯狂误报）；
   - `update_assignment`：去掉多余的 `user_requested` 参数，改为严格按该 Token 自身的权限（`read` vs `collaborate`）鉴权，且记录进变动小账本；
   - 新增受控刷新能力（可在 `get_overview` / `list_changes` 传 `refresh=true` 或提供 `refresh_platforms` 工具，内置冷却时间如 5 分钟防刷爆，满足用户“现在立刻帮我查一眼新作业”的场景）。

---

## 三、深色模式重新设计方案（解决「红得刺眼」＋「墨绿发脏污染」）

### 3.1 根因定位（`frontend/assets/css/tokens.css` & `design-system.css`）
1. **红色刺眼**：
   - `tokens.css` 第 469–471、502、542–545、561–564 行把深色危险色拉到了高饱和荧光红 `--danger: #f07171`、`#ff8a8a`、`#ff9494`，配 `0.14~0.18` 高透明底和 `0.34` 发光边框，在纯深底上强烈眩光。
2. **墨绿发脏 / 视觉污染**：
   - `tokens.css` 第 599–670 行（Dark Moss）把**整屏背景、卡片、侧栏、边框、次级文字全都染上了高色偏黄橄榄绿**（`#111510`、`#191f17`、`#20281e`、`#2d3629`、`#7f8977`），与红/蓝/黄标签叠在一起严重串色发浑；
   - 深色模式**漏掉了对 6 平台来源前景色**（`--color-source-haoke: #2f8a64`、`--color-source-canvas: #c45b55` 等）的深色重校，且 `design-system.css` 第 2537–2542、3209–3216 行存在硬编码 `rgba(...)` 浅色值。

### 3.2 重设计核心视觉原则（对齐 Linear / Apple Dark Mode 克制质感）
1. **基底回归纯净中性深炭灰，彻底取消整屏染色**：
   - **深邃蓝（Dark Blue）**：极净微冷深炭灰基底（`#0f1116` 页面 → `#161920` 卡片 → `#1d212b` 抬升层），文字用纯净中性白/柔灰（`#e9ecf2` / `#9aa3b2` / `#6f7887`），钴蓝 `#6b9bf4` 仅用于主交互与激活态。
   - **松烟青苔（Dark Moss 重设计）**：彻底抛弃发黄的泥浆绿底色！基底改为**极克制的微暖松烟炭黑**（`#111211` 页面 → `#181a18` 卡片 → `#202320` 浮层，色偏压到 3% 以内，温润纯净绝不泛绿发脏），文字回归干净暖白/中性灰（`#eceee9` / `#a2a89f` / `#737971`）；“青苔绿”只作为克制的点缀色（主按钮、激活指示条、勾选态），且色相从发黄泥绿改为通透清雅的**松柏玉绿（`#6fa584` / 高亮字 `#96c7a8`）**。
2. **深色红全面降饱和、柔边框、控面积**：
   - `--danger: #d97b78;`（低眩光柔陶红，清晰可读、夜晚绝不刺眼）
   - `--color-danger-hover: #e4918e;`
   - `--button-danger-text: #df8c89;`
   - `--danger-soft: rgba(217, 123, 120, 0.10);`
   - `--danger-border: rgba(217, 123, 120, 0.24);`
   - `--color-danger-tint: rgba(217, 123, 120, 0.06);`
   - `--color-danger-card: rgba(217, 123, 120, 0.05);`
   - `--color-danger-badge-bg: rgba(217, 123, 120, 0.14);`
   - `--color-danger-muted-text: #bd8b89;`
3. **补齐深色模式下 6 平台来源色 & 日程色统一柔彩校准（告别暗沉脏色）**：
   - `--color-source-canvas / --src-canvas`: `#cf7e79`（柔砖红，与逾期告警红拉开层次）
   - `--color-source-haoke / --src-haoke`: `#5eb38a`（清透玉绿，不再发黑发脏）
   - `--color-source-zhixuemeng / --src-zxm`: `#6fa0e0`
   - `--color-source-zhihuishu / --src-zhs`: `#d4a253`
   - `--color-source-ketangpai`: `#69a2f0`
   - `--color-source-tongjioj`: `#4eb5ab`
   - `--color-source-project / --src-project`: `#9f8cd6`
   - `--color-source-custom / --src-custom`: `#8f99a8`
   - 同步把 `design-system.css` 里硬编码的平台标签边框和详情圆圈底色改为引用 CSS 变量（柔底透明度统一压到 `0.12`，边框 `0.22`），确保深浅两套主题同样清透干净。

---

## 四、执行落地清单（切换至 `canvas-dashboard` 工作区后直接执行）

1. **后端重做**：`routes/agent_v2.py`、`agent_ledger.py`、`agent_auth.py`、`platform_state.py`（补记录本地状态变动进账本）、`agent_refresh.py`、`tests/test_agent_v2.py`。
2. **前端 Agent 页重做**：`frontend/templates/dashboard/_agent.html`、`frontend/assets/js/features/agent.js`。
3. **深色模式重设计**：`frontend/assets/css/tokens.css`、`frontend/assets/css/design-system.css`（消除硬编码浅色 rgba）。
4. **验收验证**：跑通 `pytest tests/test_agent_v2.py` 与相关前端回归测试，启动隔离预览实际核验「深邃蓝深色 + 松烟青苔深色」的逾期红卡片、平台来源标签与 Agent 连接页，并拿 **Muse** 实测一键复制连接卡与定时静默轮询。
