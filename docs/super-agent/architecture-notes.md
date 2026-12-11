# Super-Agent 架构边界备忘（原工作区 AGENTS.md 留档）

> 来源：原 `super  agent` 工作区 `AGENTS.md`，2026-12-11 并入本仓库留档。
> 注意：原文引用的 `outline.md`（v2.0 草稿）与 `plan.md` 从未在该工作区创建，本备忘仅为规划期共识记录，不代表已验证结论；后续实现以本仓库 `AGENTS.md`、`docs/module-contracts.md` 与 `roadmap.md` 为准。

## 1. 一句话定位
面向高校学生的开源 24 小时云端学业 Personal Super-Agent：以 **DeepSeek Harness (`dsh`)** 为基座构建完整的 Super-Agent 上下文管理与记忆调度架构，并与独立解耦的 **Academic Core（确定性学业事实引擎 & MCP）**深度融合。

## 2. 核心架构边界（规划期共识，请勿擅自推翻）
1. **Super-Agent 核心架构**：保留 `dsh`（Cordis）内完整的 Router-Worker 上下文隔离、L0–L3 四层记忆调度与主动唤醒引擎，不得退化为线性对话拼接或薄胶水。
2. **数据底座解耦**：`Academic Core` 作为独立模块通过标准 MCP 暴露（双轨：同济容器本地 `stdio` + 2C8G 轻量公网 Remote MCP），既护航内部可靠性，也兼容 Meta Muse / Grok Bot 等外部 PA。
3. **分级采集与合规边界**：Tier 1 走零浏览器纯 HTTP；Tier 2 走本机浏览器扩展桥接或人机协同认证 + Agent Skill 自适应抓取；不在容器内跑重型 noVNC，不代交作业/代刷网课，不绕过验证码/反爬校验。
4. **品牌与通道解耦**：启迪书院视觉特色独立封装为可白标化的 `dsh` Theme 插件；消息通道抽象为 `Channel Adapter`（合规企业微信主推 + 个人微信 iLink 风险隔离可选）。
5. **生态定位**：面向普通学生用多模态群消息/截图/PDF 吞吐；开放连接器约定面向借助 AI 的开发者，采用单文件/外部 MCP 遵循单一 JSON Schema，不造重型专有 SDK。

## 3. 未验证项（编码前需最小 PoC）
原文第 2 节所列 4 项前置技术假设均处于 `pending`：
1. 同济 `dsh` 扩展边界；
2. 企业微信接入；
3. 浏览器扩展回传机制；
4. 单人分层验收边界。

## 4. 配套资料
- `assets/studyhub-reference.png`：StudyHub 实机界面参考截图（`meeting02-visual.html` 素材来源之一）。