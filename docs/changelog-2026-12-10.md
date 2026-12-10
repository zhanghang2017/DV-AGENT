# 2026-12-10 修改记录

本文汇总 2026-12-10 完成的前端 UI 优化、执行内核（Codex 对齐）改造、日志问题排查与安全防御加固，以及对应的构建与测试验证结果。

---

## 一、前端 UI 与交互体验优化

### 1. 输入框样式修复与冗余清理
- 修复了输入区工具栏布局错乱问题，清理了冗余 CSS 规则。
- 涉及文件：`src/ui/index.html`、`src/ui/style.css`、`src/ui/app.js`。

### 2. Codex 风格 Todo 清单与可折叠 Worker 子任务面板
- 新增 [task-panels.js](file:///D:/DV-AGENT/src/ui/task-panels.js) 与对应单元测试 [task-panels.test.mjs](file:///D:/DV-AGENT/tests/task-panels.test.mjs)：
  - `#todo-panel`：展示 Codex 风格圆形状态图标（完成/进行中旋转/失败/待办）、计数（`done/total`）及点击折叠/展开。
  - `#worker-panel`：在输入框上方默认折叠展示并发子任务运行汇总，点击展开可查看每个 worker 的状态、活动提示、耗时与摘要/错误。
- 新增轻量状态条（`statusOnly`）：当没有 `todos` 且非待确认计划（仅 `graphNode` 活跃）时，不再复用 Todo 卡片外框、`当前状态` 标题和绿色胶囊，仅展示单行旋转动画与状态文案（如 `规划中…`）。

### 3. 流式动画防抖与工作过程对齐 Codex
- **修复流式输出时 Todo/Worker 动画卡顿**：在 [app.js](file:///D:/DV-AGENT/src/ui/app.js) 的 `renderTodoPanel()` 与 `renderWorkerPanel()` 中缓存上次渲染结果（`_lastHtml`、`hidden`、折叠/展开及 `statusOnly` 状态），避免每次流式 `delta` 重建 SVG DOM 节点导致旋转动画重置卡顿。
- **实时工具提示与工作过程折叠**：在 [turn-view.js](file:///D:/DV-AGENT/src/ui/turn-view.js) 与 [turn-view.test.mjs](file:///D:/DV-AGENT/tests/turn-view.test.mjs) 中：
  - 运行中在摘要行实时显示当前工具/阶段名称与耗时（`<phaseText> · <elapsed>`），并默认保持展开，避免部分输出刚出现就被折叠。
  - 完成后自动折叠为 `Worked for ... ›`（最终回答在折叠块之外）；保留用户手动切换的优先级，纯单轮问答隐藏过程折叠块。

---

## 二、后端执行内核与日志问题修复

### 1. 工具分类与 Craft 模式对齐 Codex
- [tool_policy.py](file:///D:/DV-AGENT/packages/ai/dv_agent/tool_policy.py)：拆分 `navigation`（`browser_open`、`browser_navigate`）与 `readonly`（`browser_search` 等），在 Ask / Plan 规划阶段放行只读检索与导航。
- [state_machine.py](file:///D:/DV-AGENT/packages/ai/dv_agent/state_machine.py)：
  - Craft 模式入口调整为 `_craft_node`：首轮直接拥有完整工具与并发 `parallel_tasks`，简单问答/单步操作直通完成；多步骤复杂任务（3 步及以上）引导先调用 `todo_update` 建立实时任务清单（或按需调用 `plan_submit` 自动批准进入分步执行）。
  - 将 `MODE_POLICIES["craft"].visual_verify` 设为 `False`：对齐 Codex，不再强制进入独立 `_verify_node` 验收节点，改为在 `_craft_node` / `_executor_node` 提示词中引导模型自行核实结果。
- [runtime.py](file:///D:/DV-AGENT/packages/ai/dv_agent/runtime.py)：在 `update_todos` 中仅对已批准正式计划（`plan.status == "approved"`）锁定步骤 ID，Craft 直通模式下允许像 Codex 的 `update_plan` 一样随时创建与动态调整 Todo 步骤。

### 2. 日志排查修复（`runId: d178836f-8bdf-4e3e-838e-ff753bb52b47`）
- **精简 `_PAGE_MUTATING_TOOLS`**：在 [runtime.py](file:///D:/DV-AGENT/packages/ai/dv_agent/runtime.py) 中移除 `browser_navigate`、`browser_open`、`browser_search`、`browser_scroll`，避免纯浏览/导航操作误标为 `mutated_page=True`。
- **优化 `verification_submit` 校验提示**：当 `valid`（最后一次副作用之后的成功 `readonly` 调用）为空或 `references` 不匹配时，返回明确引导与可用 `call_id` 示例，并在 Schema 中标注 `references` 须传 `tool_call` 的 `id`。
- **DSML 工具调用标签泄露防护**：
  - 在 `_finalize_node` 提示词明确禁止调用工具及输出 `DSML/XML` 标签。
  - 在 [runtime.py](file:///D:/DV-AGENT/packages/ai/dv_agent/runtime.py) 新增 `_strip_dsml_tool_blocks()`，对流式 `delta` 与最终落盘 `response["content"]` 同步拦截剥离 `<｜DSML｜...>` / `<｜｜DSML｜｜...>` 块；若整条消息清洗后为空，自动移除空占位消息以保留前一条有效 `answerMessageIndex`。

### 3. 去除默认执行预算限制（保留自动压缩）
- [data-validation.ts](file:///D:/DV-AGENT/src/desktop/data-validation.ts) & [storage-worker.ts](file:///D:/DV-AGENT/src/desktop/storage-worker.ts)：将 `DEFAULT_EXECUTION_LIMITS` 调整为 `{ maxActiveMs: 0, maxModelRequests: 0 }`（默认不限时、不限请求次数），允许 `maxModelRequests = 0`，并在读取旧版 `{900000, 100}` 配置时自动迁移归零。
- [execution.py](file:///D:/DV-AGENT/packages/ai/dv_agent/execution.py)：将 `DEFAULT_LIMITS` 调整为 `{"maxActiveMs": 0, "maxModelRequests": 0}`，仅当显式传入正整数预算时才启用超限拦截；保留 72K 工具清理与 85% 自动压缩机制。

---

## 三、验证结果

- **Python 后端测试**（`npm run backend:test`）：**96/96 全部通过**（`Ran 96 tests in 14.814s`, `OK`），覆盖模式路由、Craft 直通弹性 Todo 清单、工具策略、验收引用校验、DSML 泄露截断与 `answerMessageIndex` 保留。
- **前端构建与单元测试**（`npm run build` + `node --test tests/task-panels.test.mjs tests/turn-view.test.mjs tests/composer.test.mjs tests/side-width.test.mjs tests/execution-view.test.mjs`）：构建成功，**21/21 全部通过**。
