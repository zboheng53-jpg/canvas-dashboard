# Super-Agent 架构边界备忘（原工作区 AGENTS.md 留档）

> 来源：原 `super  agent` 工作区 `AGENTS.md`，2026-12-11 并入本仓库留档。
> 注意：原文引用的 `outline.md`（v2.0 草稿）与 `plan.md` 从未在该工作区创建，本备忘仅为规划期共识记录，不代表已验证结论；后续实现以本仓库 `AGENTS.md`、`docs/module-contracts.md` 与 `roadmap.md` 为准。

## 1. 一句话定位
面向高校学生的开源 24 小时云端学业 Personal Super-Agent：以 **DeepSeek Harness (`dsh`)** 为基座构建完整的 Super-Agent 上下文管理与记忆调度架构，并与独立解耦的 **Academic Core（确定性学业事实引擎 & MCP）**深度融合。

## 2. 核心架构边界（规划期共识，请勿擅自推翻）
1. **Super-Agent 核心架构**：保留 `dsh`（Cordis）内完整的 Router-Worker 上下文隔离、L0–L3 四层记忆调度与主动唤醒引擎，不得退化为线性对话拼接或薄胶水。
2. **数据底座解耦与统一采集**：`Academic Core` 需先完成后台爬虫统一（统一调度、统一时间语义、统一识别“布置 + 完成”状态）与轻量化重构，再通过标准 MCP 暴露（兼容外部 PA 与同济 `dsh` 插件）。
3. **分级采集与合规边界**：Tier 1 走零浏览器纯 HTTP；Tier 2 走本机浏览器扩展桥接或人机协同认证 + Agent Skill 自适应抓取；不在容器内跑重型 noVNC，不代交作业/代刷网课，不绕过验证码/反爬校验。
4. **品牌与通道解耦**：「启枢」的启迪书院配色、Logo 与形象封装为可白标化的主题/插件；消息通道抽象为 `Channel Adapter`（后续按需接入 iLink、QQ 机器人等）。
5. **个人服务器定位**：作为常驻采集、整理与文件上传的过渡中转层；最终主交互形态收敛为 **DeepSeek Harness (`dsh`) 插件**，将整理后的 Title 与 Artifact 同步至按学科划分的云端工作区，再向上承载教学 Agent 的 Harness 编排。

## 3. 未验证项（编码前需最小 PoC）
原文所列前置技术假设均处于 `pending`：
1. 同济 `dsh`（DeepSeek Harness）插件扩展与云端文件同步边界；
2. iLink / QQ 机器人通道接入与合规边界；
3. 浏览器扩展回传机制（Tier 2 采集）；
4. 单人分层验收边界。

## 4. 配套资料
- `assets/studyhub-reference.png`：StudyHub 实机界面参考截图（`meeting02-visual.html` 素材来源之一）。