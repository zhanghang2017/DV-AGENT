# DV-AGENT 演进规划：个人 AI 浏览器 × WorkBuddy 级桌面智能体

> 2026-12-23 更新：**统一 `ResourceService` 与上下文投影重构已落地**（`interaction_units.py` / `context_projection.py` / `resource-service.ts` / `compact_checkpoints`），实现完整请求预算、幂等外存、LRU 淘汰与 CAS 原子检查点，手动/自动/收尾压缩统一链路。
>
> 2026-12-17 更新：**Phase 1–3、Phase 4A（人机协同 `waiting_user` / `browser_handoff` / `ask_user`）、Phase 4B（`@标签页` 与 `browser_read` 结构化提取）、Phase 4C（`ToolSearch` 与 Markdown 产物分屏工作区）及可核查公开网页调研已全部落地**，并已完成内置工具整合（31→28）、上下文压缩持久化 `SKILL.md` 与中间产物防误收敛加固（`8834a83` / `17d6d81`）。当前重点转向 **可靠性基线与 30 项端到端验收（[agent-acceptance.md](agent-acceptance.md)）、面向用户的任务审计记录、统一 `SubagentRunner` 演进**；**偏好记忆（Track D）已调整至路线图最后**。详见 [架构审查与执行内核](execution-kernel.md) 与 [架构与工程原则](architecture-principles.md)。

## 1. 目标定位

围绕 **“日常好用的个人 AI 浏览器”** 与 **“类似 WorkBuddy 的全场景桌面智能体”** 双重定位，基于 DV-AGENT 0.4.0 现有架构（Electron 45 + `node:sqlite` + `safeStorage` + Python 3.14 NDJSON 后端 + Filesystem/Figma MCP），分阶段补齐浏览器感知交互引擎、日常浏览器壳体验与全场景智能体交付能力。

```mermaid
flowchart TB
    User["用户（日常浏览 + 复杂办公/研究/自动化任务）"] --> UI["DV-AGENT 桌面工作台 (Electron + UI)"]
    UI --> Browser["支柱一：个人 AI 浏览器"]
    UI --> Agent["支柱二：WorkBuddy 级智能体"]

    Browser --> B1["日常浏览器壳<br/>历史/书签/Omnibox/Ctrl+F/右键/多Profile"]
    Browser --> B2["网页感知与 CDP 引擎<br/>Wait/iframe/ShadowDOM/真实输入/文件上传/SoM"]

    Agent --> A1["任务执行范式<br/>Ask/Plan/Craft 模式 + 可视化 Todo + Human Takeover"]
    Agent --> A2["本地工作台交付<br/>受控 Shell 执行 + PDF/Word/Excel/PPT 读写 + 成果卡片"]
    Agent --> A3["规模化与记忆<br/>ToolSearch 延迟加载 + 并行 Deep Research + 三层记忆 + Skill 录制"]
```

---

## 2. 现有底座 vs 目标差距总览

| 能力域 | DV-AGENT 0.4.0 现状（2026-12-17） | 后续演进（按优先级排序） |
|---|---|---|
| **网页感知与交互** | 已有 `browser_wait`、iframe/Shadow DOM、弹窗记录、CDP 拟真输入/拖拽/上传、SoM 标注截图、`browser_read` 结构化提取、`web_search`/`web_fetch` 逐跳授权与分页投影、后台 `workTabId` 隔离与 `tabContext` 实时同步 | 30 项真实模型端到端可靠性验收（`B01–B06`） |
| **日常浏览器壳** | 多标签页、多搜索引擎、下载管理、历史/书签/密码管理、Omnibox 双路召回与去重、`Ctrl+F`、右键菜单、缩放、多 Profile 本地身份隔离与无痕窗口 | 云端账号体系与 Sync Adapter 同步抽象 |
| **本地执行与交付** | 内置 Filesystem MCP、`workspace_exec` 受控执行、`doc_read`/`doc_write`（PDF/Word/Excel/PPT）、`artifact://` 与 CSV/TSV/MD 有界富预览、Markdown 产物分屏预览/选区编辑与版本恢复 | 非 Markdown 产物（如表格/HTML 看板）交互式编辑扩展 |
| **任务规划与模式** | Ask/Plan/Craft、Plan 拒绝带反馈修订、实时 Todo/子任务面板、`waiting_user` 统一交互（`browser_handoff` + `ask_user`）、显式 `@标签页` 多页引用、可核查公开网页调研 | **面向用户的任务审计记录**（Profile、访问站点、批准动作、未知结果核查） |
| **扩展与上下文效率** | `ToolSearch`（含 `browser_tabs`/`artifact_list` 延迟加载）、`parallel_tasks` 并发隔离调研、统一 `ResourceService` 资源管理、基于交互单元与 LRU/CAS 检查点的上下文投影压缩与跨压缩 `SKILL.md` 持久化 | **统一 `SubagentRunner`（`invoke_subagent` + `#worker-panel`）**；**三层/全自动偏好记忆（置于路线图最后）** |

---

## 3. 分阶段实施路线图

### Phase 1：网页感知与稳定性跃升（P0 - 已落地）

> 状态图例：**`默认已启用`**（默认路径即可使用） · **`已有实现但需配置`**（代码已实现，需特定配置或调用参数激活） · **`待实现`**

1. **`[默认已启用]` `browser_wait` 等待原语**（实现：[browser-tools.ts](file:///d:/DV-AGENT/src/desktop/browser-tools.ts)）
   - 支持等待 `selector`（`visible` / `hidden`）、`text` 出现、`urlIncludes` 跳转、或受限延时 `ms`，并响应 `AbortSignal` 随时中断。
2. **`[默认已启用]` `iframe` 与 Shadow DOM 穿透读取**（实现：[browser-tools.ts](file:///d:/DV-AGENT/src/desktop/browser-tools.ts)、[tabs.ts](file:///d:/DV-AGENT/src/desktop/tabs.ts)）
   - 遍历 `wc.mainFrame.frames` 采集子 Frame 可交互元素，为 `ref` 绑定 `frameId`；递归穿透 `shadowRoot`，新增 `browser_select_option` 并扩展 `browser_scroll`。
3. **`[默认已启用]` JS 弹窗拦截、安全边界与无头检索**（实现：[browser-tools.ts](file:///d:/DV-AGENT/src/desktop/browser-tools.ts)、[web-tools.ts](file:///d:/DV-AGENT/src/desktop/web-tools.ts)、[runtime.py](file:///d:/DV-AGENT/packages/ai/dv_agent/runtime.py)；验收：[web-and-tab-isolation.test.mjs](file:///d:/DV-AGENT/tests/web-and-tab-isolation.test.mjs)）
   - 拦截 `alert` / `confirm` / `prompt` 避免阻塞渲染进程；`browser_read` / `browser_eval` / `web_search` / `web_fetch` 包裹随机 `nonce` 边界标记；`web_search` / `web_fetch` 支持逐跳授权（15s 总超时、最多 5 跳），`tabContext` 收窄为当前目标 `id` + HTTP(S) `origin` 并实时同步。

---

### Phase 2：日常个人 AI 浏览器体验完善（P1 - 已落地）

1. **`[默认已启用]` 现代浏览器基础功能**（实现：[storage-worker.ts](file:///d:/DV-AGENT/src/desktop/storage-worker.ts)、[omnibox-ranker.ts](file:///d:/DV-AGENT/src/desktop/omnibox-ranker.ts)、[tabs.ts](file:///d:/DV-AGENT/src/desktop/tabs.ts)；验收：[profiles-and-search.test.mjs](file:///d:/DV-AGENT/tests/profiles-and-search.test.mjs)、[omnibox-ranker.test.mjs](file:///d:/DV-AGENT/tests/omnibox-ranker.test.mjs)、[tabs-shortcut.test.mjs](file:///d:/DV-AGENT/tests/tabs-shortcut.test.mjs)）
   - **历史、书签、下载与密码管理**：SQLite 持久化存储，支持 `safeStorage` 加密凭据、Omnibox 双路召回与匹配度排序、URL 归一化去重、`Ctrl+F`、右键菜单与页面缩放。
   - **多 Profile 身份隔离与无痕窗口**：本地多 Profile 隔离（`persist:browser-<id>`）及纯内存无痕窗口，支持引导创建、重命名与级联删除。
   - **`[已有实现但需配置]` 多搜索引擎**：可在设置页切换默认搜索引擎（[search-url.ts](file:///d:/DV-AGENT/src/desktop/search-url.ts)）。
2. **`[默认已启用]` CDP 级拟真交互与视觉增强**（实现：[browser-tools.ts](file:///d:/DV-AGENT/src/desktop/browser-tools.ts)、[browser-screenshot.ts](file:///d:/DV-AGENT/src/desktop/browser-screenshot.ts)）
   - 基于 `webContents.debugger` 提供 `browser_hover`、`browser_mouse`、`browser_drag`、组合键及原生 `<input type="file">` 上传（`DOM.setFileInputFiles`）。
   - **`[已有实现但需配置]` Set-of-Mark 标注截图**：`browser_screenshot` 传入 `annotate: true` 时启用编号标注截图。

---

### Phase 3：WorkBuddy 级智能体内核与工作台（P1 - 已落地）

1. **`[默认已启用]` Ask / Plan / Craft 三模式 + 统一执行内核 + 任务/子任务面板**（实现：[state_machine.py](file:///d:/DV-AGENT/packages/ai/dv_agent/state_machine.py)、[runtime.py](file:///d:/DV-AGENT/packages/ai/dv_agent/runtime.py)、[task-panels.js](file:///d:/DV-AGENT/src/ui/task-panels.js)、[turn-view.js](file:///d:/DV-AGENT/src/ui/turn-view.js)；验收：[execution-kernel.md](file:///d:/DV-AGENT/docs/execution-kernel.md)、[test_modes.py](file:///d:/DV-AGENT/packages/ai/tests/test_modes.py)）
   - **Ask 模式**：入口直通 `qa_node`，仅放行只读、导航与控制工具（`browser_search` 已纳入只读无头/隔离检索，不抢占前台用户页）。
   - **Plan 模式**：经过 `planner_node` → `await_confirm`（支持拒绝并带反馈修订）→ `executor_node`，`replanner_node` 仅在异常时被动唤醒。
   - **Craft 模式**：默认入口为 `craft_node`（[state_machine.py#L48-L57](file:///d:/DV-AGENT/packages/ai/dv_agent/state_machine.py#L48-L57)），对齐 Codex 在执行节点中由模型自行调用只读/截图核实结果，配合 `stop_gate`（`_todo_completion_gate`）、DSML Rescue Parser 与 `artifact_landing=True` 收尾；**`[已有实现但需配置]`** 独立 `visual_verify_node` 默认关闭（`visual_verify=False`，[execution-kernel.md#L34](file:///d:/DV-AGENT/docs/execution-kernel.md#L34)），仅在显式开启 `visual_verify=True` 时走 `verification_submit` 独立验收路径。
   - **前端工作台**：Todo 与 Subagent 面板采用 keyed 增量 DOM 复用防闪烁，工具与思考过程默认收起并在头部实时展示执行状态。
2. **`[已有实现但需配置]` Modal Python 分析（`workspace_exec`）**（实现：[workspace-exec.ts](../src/desktop/workspace-exec.ts)、[runtime.py](../packages/ai/dv_agent/runtime.py)；验收：[Modal 集成测试](../tests/workspace-sandbox.integration.test.mjs)）
   - 公开网页调研使用默认 Web 工具。初始化 Modal 分析环境后，模型可按需激活脚本分析。用户确认上传后，每次执行使用独立且禁用出站网络的沙箱，读取显式提供的输入并导出声明的产物。
3. **`[默认已启用]` 多格式文档读写、受控产物预览与成果交付卡片（Artifacts）**（实现：[artifacts.ts](file:///d:/DV-AGENT/src/desktop/artifacts.ts)、[artifact-preview.ts](file:///d:/DV-AGENT/src/desktop/artifact-preview.ts)、[application.ts](file:///d:/DV-AGENT/src/desktop/application.ts)；验收：[artifact-actions-and-preview.test.mjs](file:///d:/DV-AGENT/tests/artifact-actions-and-preview.test.mjs)、[test_phase3_tools.py](file:///d:/DV-AGENT/packages/ai/tests/test_phase3_tools.py)）
   - 提供 `artifact_write`/`read`/`list` 与 `doc_read`/`doc_write`（PDF/Word/Excel/PPT），自动过滤 `.scratch/` 与辅助脚本，并在对话底部渲染成果交付卡片（支持 `artifact://` 与 CSV/TSV/Markdown 有界富预览、系统打开与资源管理器定位）。

---

### Phase 4：规模化协作、人机协同与记忆（P2 - 核心能力已落地，余项按序推进）

按产品价值与架构依赖分批推进：

1. **`[默认已启用]` Phase 4A：统一「人机协同交互（`waiting_user`）」与安全恢复机制（已落地）**（实现：[runtime.py](file:///d:/DV-AGENT/packages/ai/dv_agent/runtime.py)、[host.ts](file:///d:/DV-AGENT/src/desktop/host.ts)、[browser-tools.ts](file:///d:/DV-AGENT/src/desktop/browser-tools.ts)、[app.js](file:///d:/DV-AGENT/src/ui/app.js)；验收：[test_phase4a_interactions.py](file:///d:/DV-AGENT/packages/ai/tests/test_phase4a_interactions.py)、[phase4a-confirmation-and-recovery.test.mjs](file:///d:/DV-AGENT/tests/phase4a-confirmation-and-recovery.test.mjs)）
   - **任务授权与关键动作确认**：在现有工具分类与逐工具授权基础上，明确任务可访问的 Profile、站点与数据边界；对发送消息、提交表单、上传文件等关键副作用动作，确认界面必须展示**实际收件人、目标站点与将提交的数据**；页面跳转、目标或内容变化后，**原确认自动失效**（参考 [Chrome Auto Browse](https://support.google.com/chrome/answer/16821166?hl=en)、[Comet Enterprise](https://www.perplexity.ai/comet)）。
   - **网页人工接管（`browser_handoff`）与双向隔离**：除 Agent 遇到登录墙/验证码/2FA 主动请求接管外，支持**用户主动接管**与**随时取消**；接管期间用户的凭据/敏感输入**与模型上下文严格隔离**（不记录、不回传给模型）；恢复前重新核对当前账号、页面状态与待执行动作。
   - **中断/重启恢复与防重复提交**：基于现有检查点与 `interrupted` / `timeout` 状态，明确重启或断线后对「结果未知操作」的核查规则——例如提交后断线，恢复时必须**先查询提交结果再决定后续动作**，避免重复提交（参考 [ChatGPT agent](https://openai.com/index/introducing-chatgpt-agent/)）。
   - **结构化选项确认（`ask_user`）**：遇到输出形式或关键口径歧义（如数据分析结果需要对话内 Markdown 总结、Excel/CSV 表格、Word/PDF 报告还是 HTML 可视化看板）时，通过素雅单选/多选卡片让用户一键确认，避免未经询问默认耗时生成重度产物（默认未指定格式时优先对话内直接呈现结论）。
   - **契约打磨**：`todo_update` 按 `id` 更新状态时自动继承已有 `title`，消除无意义报错重试。
2. **`[默认已启用]` Phase 4B：显式 `@标签页` 多页协同与结构化网页提取原语（已落地）**（实现：[tab-picker.js](file:///d:/DV-AGENT/src/ui/tab-picker.js)、[tabs.ts](file:///d:/DV-AGENT/src/desktop/tabs.ts)、[host.ts](file:///d:/DV-AGENT/src/desktop/host.ts)、[browser-tools.ts](file:///d:/DV-AGENT/src/desktop/browser-tools.ts)；验收：[phase4b-tabs-and-extract.test.mjs](file:///d:/DV-AGENT/tests/phase4b-tabs-and-extract.test.mjs)、[test_modes.py](file:///d:/DV-AGENT/packages/ai/tests/test_modes.py)）
   - **显式 `@标签页` 引用与授权失效**：对标 Chrome Gemini，在默认只传 1 个目标页 `origin` 的隐私基线之上，支持输入框 `@` 提及与 `+ 添加标签页` 双入口挂载最多 10 个标签页（展示 Favicon + 标题 + `origin`）；UI 以紧凑 Chip 展示当前共享标签页并支持随时移除；**页面发生跨 `origin` 跳转、关闭或切换 Profile 时，前后端联动自动失效授权**。
   - **结构化提取原语（统一收敛至 `browser_read`）**：为只读工具 `browser_read` 增加 `include`（`text`/`elements`/`tables`/`links`）、`tabId`、`selector`、`query`、`sameOriginOnly`、`offset`、`limit`、`maxRows` 参数，穿透 `iframe` 与 `Shadow DOM` 提取结构化数据并返回有界分页元信息与 `<untrusted_page_content nonce="...">` 边界包裹。
3. **`[默认已启用]` Phase 4C：Artifact 分屏工作区（Markdown）与 ToolSearch（工具延迟加载）（已落地）**
   - **`[默认已启用]` Artifact 分屏工作区（Markdown）**（实现：[artifact-workspace.js](file:///d:/DV-AGENT/src/ui/artifact-workspace.js)、[artifact-revisions.ts](file:///d:/DV-AGENT/src/desktop/artifact-revisions.ts)；验收：[artifact-markdown-preview.test.mjs](file:///d:/DV-AGENT/tests/artifact-markdown-preview.test.mjs)）：支持在专用分屏面板中预览报告、选区局部微调、版本历史对比与恢复。
   - **`[默认已启用]` ToolSearch（工具延迟加载）**（实现：[tool_policy.py](file:///d:/DV-AGENT/packages/ai/dv_agent/tool_policy.py)、[runtime.py](file:///d:/DV-AGENT/packages/ai/dv_agent/runtime.py)；验收：[test_tool_search.py](file:///d:/DV-AGENT/packages/ai/tests/test_tool_search.py)）：外部 MCP 工具与 `doc_write`/`browser_drag`/`browser_tabs`/`artifact_list` 默认延迟加载，首轮仅暴露核心工具 + `tool_search` 元工具与纯只读能力索引，按需 Append-Only 激活（保护前缀 Prompt Cache），并在历史已用与 `deliverables` 明确声明时首轮直通预激活。
4. **`[部分落地]` Phase 4D：可核查 Deep Research、统一子智能体底座与数据生命周期**
   - **`[默认已启用]` 可核查公开网页调研**（实现：[research_intent.py](file:///d:/DV-AGENT/packages/ai/dv_agent/research_intent.py)、[research-scope.ts](file:///d:/DV-AGENT/src/desktop/research-scope.ts)；验收：[test_research_approval_and_intent.py](file:///d:/DV-AGENT/packages/ai/tests/test_research_approval_and_intent.py)、[research-smoke.cjs](file:///d:/DV-AGENT/scripts/research-smoke.cjs)）：已支持无工具意图分类、来源范围确认、隔离后台页并发采集与证据引用核查。
   - **`[待实现]` 统一子智能体执行底座（`SubagentRunner`）与业务智能体导入**（对标 Claude Code Subagents / OpenAI Agents SDK，详见 [multi-subagent-architecture.md](file:///d:/DV-AGENT/docs/multi-subagent-architecture.md)）：
     - **正交边界**：`todo_update`（进度/状态）与 Subagent（隔离执行）保持正交不合并；无需独立上下文或专属权限的业务流程优先使用 `Skill`。
     - **统一底座双入口**：将现有 `parallel_tasks` 抽象为共享 `SubagentRunner`（隔离 `worker_chat`/`worker_run`、预算熔断、后台独立只读标签页 `tabIsolation`、前端 `#worker-panel` 实时观测），同时支撑**临时并发调研（`parallel_tasks`）**与**具名/导入业务子智能体（`invoke_subagent` + `Agent Profile`）**；子智能体权限严格受限于当前会话 Profile 与工具白名单，不可越权绕过父级授权。
   - **`[待实现 - 置于路线图最后]` 全自动后台提炼与覆盖式偏好记忆**（详见 [memory-architecture.md](memory-architecture.md)）：待基线验收、任务审计与统一 `SubagentRunner` 完成后推进；采用 SQLite `memories` 原子条目表 + 对话后异步提炼与覆盖（`ADD/UPDATE/DELETE/NOOP`）+ 相关性有界注入，严格执行无痕模式不落盘与防网页间接提示注入边界。

---

## 4. 跨工具数据边界、任务审计与端到端评测门槛（P0 / P1 基线）

1. **`[P0]` 跨工具数据边界**（参考 [OpenAI Agent 提示注入设计](https://openai.com/index/designing-agents-to-resist-prompt-injection/)）
   - DV-AGENT 同时具备读取登录网页、操作本地文件、调用 MCP 与执行 Shell 的能力。除现有 `nonce` 标记内容边界外，运行时权限检查必须明确**数据从哪里读 → 能发到哪里 → 由哪个运行时检查**，覆盖**模型读取、跨站传输、文件上传与长期记忆写入**四条高风险通道，防止间接提示注入导致跨边界数据外泄或记忆污染。
2. **`[P0]` 端到端任务评测与发布门槛**（现有单测/构建/桌面 smoke 基线见 [execution-kernel.md](file:///d:/DV-AGENT/docs/execution-kernel.md#L50)）
   - 为各阶段定义真实用户场景与量化通过条件。首批建立 **4 条核心端到端评测流程**：① 跨页调研、② 登录接管、③ 提交后断线恢复、④ 网页数据交付为表格。
   - 度量指标：**任务完成率、人工介入次数、端到端耗时、Token/调用成本**；并将**越权读取、重复提交**设为阻断发布的硬红线。
3. **`[P1]` 面向用户的任务审计记录**（参考 [Comet 审计能力](https://www.perplexity.ai/comet)）
   - 在 Todo 进度之外提供可读的任务记录，清晰回答：**使用了哪个 Profile 身份、访问了哪些站点、用户批准了什么动作、哪些操作已确认生效、哪些操作结果未知**。

---

## 5. 关联架构文档

- **架构与工程原则（Benchmark-First 与机制优先）**：详见 [architecture-principles.md](file:///d:/DV-AGENT/docs/architecture-principles.md)
- **Harness 运行时架构（四层熔断、自适应上下文与并发隔离）**：详见 [harness-architecture.md](file:///d:/DV-AGENT/docs/harness-architecture.md)
- **多子智能体（Multi-Subagent）与任务分发规划**：详见 [multi-subagent-architecture.md](file:///d:/DV-AGENT/docs/multi-subagent-architecture.md)
- **全自动后台提炼与覆盖式记忆架构**：详见 [memory-architecture.md](memory-architecture.md)

---

## 6. 全链路闭环问题清单（P0–P2 代码审查基线，已于 2026-12-13 完成修复与验证）

以下问题基于对 `packages/ai/dv_agent/*.py`、`src/desktop/*.ts`、`src/ui/*.js` 的全链路静态审计整理，已完成全量修复、构建验证（`npm run build`）、单测（`137/137` Python 后端测试 + `15/15` 定向 Node 测试）及真实 AI 端到端测试（Plan 生成/修订/执行与 Craft 对话闭环）。

### P0（关键机制断裂 / 并发状态损坏 / 闭环死锁）
1. **`[已完成]` `parallel_tasks` 工具闭包串用父 Run 状态与授权锁**（`packages/ai/dv_agent/runtime.py`、`src/desktop/host.ts`）
   - 为每个 worker 独立调用 `make_tools(worker_run, worker_session)` 生成隔离 `ToolRegistry`，并在 `DesktopHost` 中支持 `:worker:` 子任务映射父任务上下文与独立权限队列。
2. **`[已完成]` `settled` 与 `_finalize_node` 收尾自相矛盾死锁**（`packages/ai/dv_agent/state_machine.py`）
   - 在 `_finalize_node` 入口判定：若已满足 `executionOutcome == "completed"` 或 `settled=True` 且已有最终答复，直接同步产物并返回，避免空转或触发二次 `BudgetExceeded`。
3. **`[已完成]` `browser_task_resolve` URL 指纹不一致与证据被后续导航覆盖**（`packages/ai/dv_agent/runtime.py`、`src/desktop/browser-tools.ts`）
   - 前后端统一剥离 `#fragment` 后计算 SHA-256 `pageKey`/`targetKey`；`latest_by_tab` 仅收集包含 `browserEvidence` 的成功 `browser_read` trace。
4. **`[已完成]` UI 多标签并发仍依赖单例 `state.running`**（`src/ui/app.js`）
   - Composer 状态、Stop 按钮、模式/模型禁用全面改用 `runningChat()`，历史删除保护改用 `state.runs` 全量活跃集合。

### P1（单业务场景假设 / 启发式硬编码 / 状态机与工具契约缺口）
5. **`[已完成]` Craft 模式正则启发式阻断工具调用**（`packages/ai/dv_agent/runtime.py`）
   - `_require_open_task_clarification` 接入 `tab_context`（存在活动网页时不再误报目标不明），并取消对 `parallel_tasks` 的正则硬拦截。
6. **`[已完成]` Plan `_executor_node` 软着陆未收敛与节点生命周期不对称**（`packages/ai/dv_agent/state_machine.py`）
   - 抽离 `_reconcile_settled_todos`，使 `craft_node` 与 Plan 模式 `_executor_node` 共享一致的软着陆 `in_progress -> done` / `pending -> skipped` 收敛机制。
7. **`[已完成]` `final_reply` 跳过上下文压缩且写-交两步无法原子闭环**（`packages/ai/dv_agent/runtime.py`）
   - 移除 `final_reply` 对 `compact_history` 的跳过限制，防止最后一轮追加收尾提示时触发 `CONTEXT_LIMIT`。
8. **`[已完成]` `web_search` 仅适配 Bing DOM 解析**（`src/desktop/web-tools.ts`）
   - 新增 DuckDuckGo 与 Baidu 解析器，并对非 2xx 响应显式返回 `httpStatus` 与反爬/限流引导说明。
9. **`[已完成]` 产物目录按 `runId` 强隔离导致跨轮次只读继承与脚本交付受阻**（`src/desktop/artifacts.ts`、`src/desktop/host.ts`）
   - `host.ts` 透传 `deliverablesOnly` 至 `ArtifactsStore.list`，且 `artifact.read` 在 `scoped=True` 未命中当前 `runId` 草稿时自动回退读取会话根目录已交付产物。
10. **`[已完成]` 并行 Worker 配额未并入父任务总账**（`packages/ai/dv_agent/runtime.py`）
    - `_run_parallel_tasks` 在每个 worker 结束时将其 `modelRequests`、`promptTokens`、`cachedTokens`、`modelMs`、`toolMs`、`toolCalls` 汇总计入父任务 `metrics`。

### P2（边界体验 / 局部校验与 UI 细节缺陷）
11. **`[已完成]` `task-panels.js` 缺失 `craft_node` 文案、未区分 `skipped` 图标、修订计划未清空旧反馈**（`src/ui/task-panels.js`）
    - 补齐 `skipped` 状态映射与横线圆圈图标；以 `runId:revision:summary:steps` 复合键重置 `.plan-feedback` 文本框。
12. **`[已完成]` `ask_user` 单选默认选中首项、`user-handoff-btn` 异常后卡死禁用**（`src/ui/app.js`）
    - 移除单选默认 `checked` 强绑定；为 `user-handoff-btn` 补充 `try / finally` 恢复 `disabled = false`。
13. **`[已完成]` `browser-tools.ts` / `workspace-exec.ts` / `toolResult.save` 边界加固**（`src/desktop/browser-tools.ts`、`src/desktop/workspace-exec.ts`、`packages/ai/dv_agent/runtime.py`）
    - `browser_drag` 接入 `authorizeCritical` 关键动作确认；`workspace-exec.ts` 超时 `killProcessTree` 增加 1.5s 强行收口兜底；`runtime.py` 记录 `toolResult.save` 异常日志并在超长截断时附加长度提示。

---

## 7. 2026-12-15 日志审查后的实施与验收（2026-12-16）

基于 `data/dv-agent.sqlite`（会话 `56c971d5`）长程执行日志审查，结合当前 0.4.0 双进程架构评估，下一阶段按 **Track A → Track B → Track C** 顺序推进：

### Track A：`[已落地]` 长程执行闭环与 ToolSearch / 技能契约加固（P0）
子任务切换模型时使用目标模型自己的凭据。未知模型或读取凭据失败时，该子任务结束并报告原因。

1. **通用页面视觉还原度、预算软着陆与截图超时**（`src/desktop/browser-screenshot.ts`、`packages/ai/dv_agent/runtime.py`、`packages/ai/dv_agent/state_machine.py`）：
   - 预算耗尽软着陆存在未完成 Todo/未验证产出时固定落盘 `executionOutcome="incomplete"`，禁止误判成功；
   - `browser_screenshot` 拆分等待就绪与 `Page.captureScreenshot` 阶段超时，超时/超限时返回降级建议（切换可见区域或分段截图）。
2. **`skill_read` 碎片化读取与压缩后重复读取**（`packages/ai/dv_agent/runtime.py`、`packages/ai/dv_agent/compact.py`、`packages/ai/dv_agent/skills.py`）：
   - 支持单次 `skill_read` 批量读取目录内多个文档；`clear_tool_results` 清理旧工具输出时保留已读技能轻量索引摘要，防止丢失技能上下文后重复读取。
3. **延迟加载工具误报 `TOOL_NOT_ALLOWED`**（`packages/ai/dv_agent/runtime.py`、`packages/ai/dv_agent/tool_policy.py`）：
   - 区分策略禁止与未通过 `tool_search` 激活的延迟工具，后者返回 `TOOL_DEFERRED_NOT_ACTIVATED` 自愈引导；命中 `Skill` 时自动预激活其关联工具。

### Track B：`[已落地]` Phase 4D 可核查的公开网页调研（P1）
- 在 Plan 模式的 `plan_submit.researchOrigins` 列出来源网站，用户在计划卡片确认后，通过 `parallel_tasks` 启动后台调研。子任务使用本次任务选择的模型。
- 每个子任务使用独立临时会话和后台页。Electron 宿主绑定标签页、来源及工具权限，网络请求限定已确认的网站和公开网络地址。取消与结束后关闭页面、连接及临时会话数据。
- 浏览器读取返回可核查的来源证据，合成报告引用已有证据 ID。验收使用 `node scripts/run-smoke.mjs --research`。具名业务智能体与统一调度抽象留待第二个执行入口出现时推进。

### Track C：`[已落地]` Phase 4C 产物分屏预览与选区编辑
- 产物卡片的「编辑 Markdown」在 AI 面板打开工作区。选择源码片段、生成修改建议、对比并确认提交。工作区可查看历史版本，恢复会创建新版本。原交付链接仍打开当时发布的文件。
- CSV / TSV 保持只读源码与表格预览。源码、表头和表格共用 HTML 预览字节预算。工作区首版支持 1 MiB 内的 UTF-8 Markdown。

### Track D（路线图最后）：Phase 4D 全自动后台提炼与覆盖式偏好记忆（`[待实现 - 最低优先级]`）
- **定位与方案**：详见 [memory-architecture.md](memory-architecture.md)。排在可靠性基线验收、面向用户的任务审计与统一 `SubagentRunner` 之后推进；对标 ChatGPT Memory、Claude Memory/Projects 与 Dia，采用**零打扰全自动后台提炼 + 同主题自动覆盖 + 按需有界注入**，替代早期手动大文本框方案，适配多身份（Profile）、多爱好及高频变更场景。
- **M1（底座与提炼闭环）**：新增 SQLite `memories` 表（`profile_id` / `scope` / `category` / `topic_key` / `status`），在任务正常收尾后异步提炼用户原始输入（严格剥离网页/MCP 不可信内容以防间接提示注入），输出 `ADD/UPDATE/DELETE/NOOP` 并经代码层校验落盘；`run.start` 按预算（≤ 1200 字）快照注入。
- **M2（相关性筛选与管理 UI）**：按当前任务与 `tabUrl` 相关性筛选注入条目并执行 LRU 容量淘汰（单 Profile 上限 100 条）；设置页提供「自动记忆」总开关、分类查看、单条删除与一键清空入口。
- **M3（安全对抗与同步边界）**：补齐网页间接提示注入诱导写入记忆的红队自动化测试，并定义云端同步白名单（仅同步 `scope='profile'` 脱敏条目，无痕模式绝不落盘）。
