# Super-Agent 改造规划基线

本目录收录 Super-Agent 改造的规划文档，2026-12-11 自原 `super  agent` 工作区（`C:\Users\zhangboheng\Desktop\super  agent`）并入。后续改造工作以本仓库（canvas-dashboard）为唯一工作区继续，不再另建工作区。

这些是规划与愿景材料，不是当前实现状态的记录；实现契约以 `../module-contracts.md`、`../development.md` 和 `AGENTS.md` 为准。

## 文件索引

| 文件 | 内容 | 原文件名 |
|---|---|---|
| `roadmap.md` | 总体目标、两阶段路线、现有资源、发展方向与愿景 | `plan-334035af.md` |
| `mcp-v2-plan.md` | Agent/MCP v2 接入方案（连接口令、Token 权限、巡检轮询） | 同名 |
| `mcp-v2-redo-spec.md` | MCP v2 重做规格（Token 吊销缺陷修复、连接卡、深色模式重设计） | 同名 |
| `meeting.md` | 第一次会议纪要：定位冲击、发展方向与资源 | 同名 |
| `meeting02.md` | 第二次会议需求草稿（PA 生态位叙事） | 同名 |
| `meeting02-guide.md` | 第二次会议讲解提纲 | 同名 |
| `meeting02-visual.html` | 第二次会议自包含可视化页面（800KB，单文件） | 同名 |
| `architecture-notes.md` | 架构边界与 4 项待验证 PoC 假设留档 | `AGENTS.md` |
| `assets/studyhub-reference.png` | StudyHub 实机界面参考截图（`meeting02-visual.html` 素材来源） | `image.png` |

## 脱敏说明

- `roadmap.md` 已移除服务器主机地址、SSH 用户、私钥路径与连接命令；这些信息保存在仓库之外的本人本地笔记中。
- 其余文件未发现私钥、口令、令牌或 Cookie 等敏感内容；`canvas-dashboard.xyz` 为已公开的上线域名。
- 红线不变：私钥内容、口令、令牌、Cookie、服务器敏感连接信息及真实业务数据严禁写入本仓库、日志或 Markdown。