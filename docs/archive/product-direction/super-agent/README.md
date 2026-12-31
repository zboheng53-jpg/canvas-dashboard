# 「启枢」Super-Agent 改造规划基线

本目录收录「启枢」（原 Canvas Dashboard）向 Super-Agent 与 DeepSeek Harness 插件化演进的规划文档。初始材料于 2026-12-11 自原 `super  agent` 工作区并入，**最新总口径以 2026-12-26 修订后的 [`roadmap.md`](./roadmap.md) 为准**；后续改造以本仓库为唯一工作区继续。

这些是规划与演进材料，不是代码实现契约；当前代码契约见[模块约定](../../../module-contracts.md)、[开发指南](../../../development.md)和[项目协作约定](../../../../AGENTS.md)。

## 文件索引

| 文件 | 内容 | 状态 / 备注 |
|---|---|---|
| `roadmap.md` | **当前总口径**：更名「启枢」、后台爬虫与架构重构 → MCP 调整 → 启迪书院视觉并行 → Artifact + DSH 插件 → iLink/QQ 与教学 Harness | **2026-12-26 最新修订** |
| `architecture-refactor-plan.md` | **后端架构、统一时间/状态引擎、统一认证与 100x 性能重构蓝图**（4 阶段路线 + 量化压测门禁） | **2026-12-26 本地分支 Phase 1–4 已验，未合入/未部署** |
| `architecture-notes.md` | 架构边界与待验证 PoC 假设留档 | 规划期共识备忘 |
| `mcp-v2-plan.md` | 事项简化与 MCP v2 第一版接入方案 | 前两步主体已落地，供参考 |
| `mcp-v2-redo-spec.md` | MCP v2 重做与深色模式重设计规格 | 主体已落地，供参考 |
| `meeting.md` | 第一次会议纪要：定位冲击、发展方向与资源 | 历史会议记录 |
| `meeting02.md` | 第二次会议需求草稿（PA 生态位叙事） | 历史会议记录 |
| `meeting02-guide.md` | 第二次会议讲解提纲 | 历史会议记录 |
| `meeting02-visual.html` | 第二次会议自包含可视化页面（800KB，单文件） | 历史会议记录 |
| `assets/studyhub-reference.png` | StudyHub 实机界面参考截图（`meeting02-visual.html` 素材来源） | 参考素材 |

## 脱敏说明

- `roadmap.md` 已移除服务器主机地址、SSH 用户、私钥路径与连接命令；这些信息保存在仓库之外的本人本地笔记中。
- 其余文件未发现私钥、口令、令牌或 Cookie 等敏感内容；`canvas-dashboard.xyz` 为已公开的上线域名。
- 红线不变：私钥内容、口令、令牌、Cookie、服务器敏感连接信息及真实业务数据严禁写入本仓库、日志或 Markdown。
