# DV-AGENT 多子智能体（Multi-Subagent）与任务分发规划

> 状态（2026-12-10）：基础 `parallel_tasks` 已实现并完成只读路径修复；独立浏览器 worker、模型路由和实时子任务看板仍为规划。当前优先稳定通用浏览器执行内核，暂不依赖 `workspace_exec` 或专用大屏编排。见 [执行内核](execution-kernel.md)。

---

## 1. 当前底座与边界（`0.4.0`）

目前 [packages/ai/dv_agent/runtime.py](file:///d:/DV-AGENT/packages/ai/dv_agent/runtime.py) 已内置基础版并发只读工具 `parallel_tasks`：
- **已支持**：单批最多 20 个子任务，并发度 `maxConcurrency`（默认 5，上限 8），每个子任务拥有隔离的 `worker_chat`、`worker_run`（`{runId}:worker:{id}`）和 `AgentExecutor`，受 `maxModelRequests <= 8`、`maxActiveMs <= 180000` 约束，可并发调用只读网页工具与 MCP 工具。
- **当前局限**：
  1. **无独立标签页隔离**：所有子任务共享父级 `tabId`，且 `_WORKER_EXCLUDED_TOOLS` 屏蔽了 `browser_navigate` / `browser_open` / `browser_click` 等所有页面变更工具，无法并发打开不同网页调研或操作。
  2. **无角色与模型路由**：所有子任务强制复用主对话模型与同一套只读工具集，不能按角色分配专属工具或轻量模型。
  3. **无实时 UI 观测**：`worker_rt.event` 与 `worker_rt.checkpoint` 均为 `noop`，前端在子任务执行期间看不到各子 Agent 的实时状态与耗时。

worker 当前显式使用 `mode=ask`，不继承父级技能工作流，只获取父工具集里已确认的只读工具；未确认 MCP 工具、搜索开页和控制类工具均不开放。三个父模式都可调用它，但不能借子任务扩大父阶段权限。空输出、未完成及异常返回 `ok=false`，不再把正常返回等同于子任务成功。worker 不是独立 OS 进程，不隔离账户、文件系统或 MCP 会话。

---

## 2. 目标架构

在 Phase 3 的 Todo 拆解与工具底座之上，保持 **`Todo`（状态进度）与 `Subagent`（执行隔离）正交分离**，将 `parallel_tasks` 抽象为统一的 **`SubagentRunner`** 执行底座（参考 Claude Code Subagents / OpenAI Agents SDK），同时支撑**无状态并发调研**与**具名/导入业务子智能体**（无需上下文/权限隔离的业务流程仍优先用 `Skill`）：

```mermaid
flowchart TD
    Main["主控 Agent (Coordinator / Plan-Craft)"] -->|"parallel_tasks (临时并发)"| Runner["SubagentRunner 统一执行底座"]
    Main -->|"invoke_subagent (具名/导入 Profile)"| Runner
    Runner -->|"Worker 1 (role: researcher, tabIsolation: true)"| Tab1["独立后台标签页 A + AgentExecutor"]
    Runner -->|"Worker 2 (role: researcher, tabIsolation: true)"| Tab2["独立后台标签页 B + AgentExecutor"]
    Runner -->|"Specialist (Agent Profile: domain-expert)"| W3["隔离上下文 + 白名单工具/MCP + 专属模型"]
    Tab1 & Tab2 & W3 -->|"workers 状态同步"| UI["前端 #worker-panel 子任务看板"]
    Tab1 & Tab2 & W3 -->|"结构化结果汇总"| Main
```

---

## 3. 待办任务清单

### 任务一：Python 后端统一执行底座与事件流（`packages/ai/dv_agent/runtime.py`）
- [ ] **抽取统一 `SubagentRunner` 与 `Agent Profile` 模型**：同时服务 `parallel_tasks`（向后兼容）与具名/导入智能体入口 `invoke_subagent(agentId, prompt, ...)`；`Agent Profile` 支持 `{ id, name, description, systemPrompt, modelId?, toolProfile / allowedTools, mcpServers?, tabIsolation?, maxRequests? }`，且子智能体权限严格受限于父级 Profile 与工具分类白名单。
- [ ] **扩展并发任务可选参数**：每个子任务支持可选字段 `role`（角色名）、`modelId`（异构模型 ID）、`toolProfile`（`readonly` / `browser_research` / `workspace`）、`tabIsolation`（布尔值，是否申请独立后台标签页）。
- [ ] **异构模型解析**：若指定 `modelId`，从 `parent_rt.config.settings["models"]` 解析对应模型与解密后的凭据构造 `worker_ctx`，未指定时回退父模型。
- [ ] **独立标签页生命周期**：`tabIsolation=True` 时，worker 启动前调用 `host("tab.createIsolated", {"runId": worker_run_id})`，在 `finally` 中调用 `host("tab.closeIsolated", {"runId": worker_run_id})` 确保异常退出也回收标签页。
- [ ] **实时事件透传**：将 `worker_rt.event` 替换为事件转发器，向前端推送 `subagent.event`（含 `workerId`、`role`、`type`、`payload`），同时保持 `checkpoint` 为 `noop` 不污染主会话消息表。
- [ ] **级联取消**：父任务取消（`AbortSignal`）时同步取消所有活跃 worker 并触发隔离标签页清理。

### 任务二：Electron 桌面端隔离标签页管理（`src/desktop/tabs.ts`, `src/desktop/host.ts`）
- [ ] 新增 `createIsolatedTab(ownerRunId)` 与 `closeIsolatedTab(ownerRunId)`：复用 `persist:browser` 会话分区，标记为 `isolated: true`（后台运行，不抢占用户当前焦点标签页）。
- [ ] 在 `browser.run` 路由中识别 `{runId}:worker:{id}`，将工具操作定向至该 worker 专属 `tabId`，允许多个子 Agent 并发 `browser_navigate` / `browser_read` / `browser_screenshot` 互不串扰。
- [ ] 补齐只读调研权限继承策略：确认子 Agent 仅开放 `browser_navigate` + 只读读取/截图时是否继承父会话域名授权。

### 任务三：前端子 Agent 并行看板（`src/ui/execution-view.js`, `src/ui/style.css`）
- [ ] 监听 `subagent.event`，在折叠式 AI 执行过程面板内渲染“并行子任务（N）”卡片列表。
- [ ] 展示每个子 Agent 的 `role` / `id`、运行状态（运行中 / 已完成 / 失败）、实时耗时、已调用工具数与最终输出摘录。

### 任务四：自动化验证
- [ ] `packages/ai/tests/test_concurrent_runs.py`：补充异构 `modelId` 路由、`tabIsolation` 创建/异常回收、`subagent.event` 透传与级联取消单测。
- [ ] `tests/tab-isolation-concurrent.test.mjs`：验证多子 Agent 并发导航不同本地 URL 时无 `tabId` 串扰且临时标签页正确销毁。
