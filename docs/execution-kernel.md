# DV-AGENT 架构审查与下一阶段计划：执行内核

更新日期：2026-12-11。本文记录本轮已实现行为与后续边界；早期路线图中的设想不代表当前已支持。

## 当前架构

保留 Electron 管理浏览器、授权与业务持久化，SQLite Worker 管理数据库，Python 管理模型、工具及任务执行的分工。Python 使用 `RunSession` 隔离顶层任务，最多同时执行 5 个任务；每个任务拥有自己的聊天上下文、状态、检查点锁和预算。

三种模式使用同一状态机。`parallel_tasks` 是状态机中可调用的工具，worker 是它创建的逻辑子执行实例，不是 Todo 项，也不是独立进程。

| 模式 | 规划 / 入口阶段 | 执行阶段 | 完成判定 |
| --- | --- | --- | --- |
| Ask | 直接只读与浏览检索问答（放行 `readonly` + `navigation`） | 无网页/文件写操作 | 产生有效回答，且没有未恢复的工具失败 |
| Plan | `planner_node`：只读与浏览调研，提交计划后等待确认 | 按批准的 Todo 执行；重新提交计划仍需确认 | 所有步骤显式完成并提供结果 |
| Craft | `craft_node`（对齐 Codex）：首轮直接拥有完整工具与并发 worker；简单问题/单步操作直接完成，复杂多步任务按需调用 `plan_submit` 自动批准 | 按步骤执行，可局部重试及重规划 | 不强制进入独立 `_verify_node`，验证内化在执行循环中；简单问答直接完成，多步计划所有步骤显式完成后收尾 |

简单问答与单步检索在 Craft 首轮直接完成，不再强行进入 `planner_node` 或闪现“规划中”。内置技能的确定性工作流只允许调用已确认的只读 MCP 工具。

## 工具分类与权限

- 工具注册表保存 `readonly`、`navigation`（内置 `browser_open` / `browser_navigate`）、`side_effect`、`unknown` 与内部 `control` 分类。内置浏览器中 `browser_search` 归入 `readonly`，`browser_open` / `browser_navigate` 归为 `navigation`，与点击、输入、脚本执行等真正变更操作分离；未知工具默认不当作只读。
- 第三方 MCP 连接后，在“设置 → MCP 服务 → 查看工具”逐个或批量设置分类。`readOnlyHint` 只显示为服务建议，不自动赋予只读权限。
- 分类存入 MCP 配置的 `toolPolicies[原始工具名] = {classification, fingerprint}`，服务 ID 是外层配置标识。指纹来自完整工具定义的稳定序列化哈希。定义变化、新增工具和连接目标变化后需要重新确认；不依赖模型可见的临时别名。
- Ask、Plan 规划与重规划节点放行 `readonly`、`navigation` 与内部控制工具，不会获得未确认或有副作用的工具；只读并发子任务额外排除 `_PAGE_MUTATING_TOOLS`（含搜索与导航开页）。Craft 首轮入口与执行节点可在原有授权机制下调用全部已启用工具。模型即使返回未下发的工具名称，分发层也会拒绝实际调用。
- MCP 授权范围改为 `mcp-tool:` 加 `[serverId, originalToolName]` 的 JSON。会话授权只覆盖该工具，“仅本次”不留存。修改服务配置或分类会撤销相关授权。
- `full_access` 跳过授权弹窗，但不会放宽模式和节点限制。分类描述应用允许的调用范围，不能替代第三方服务自身的只读凭据或服务端访问控制。

旧配置无需数据库迁移：没有 `toolPolicies` 的第三方工具按“未确认”处理，可能需要在 UI 重新分类后才能继续在 Ask 中使用。

## 任务完成与证据

`todo_update` 完整替换步骤状态，但必须保留批准计划中的步骤 ID 集合，不得用删除待办伪造完成。完成项需要非空 `result`，可通过 `references` 引用已有成功工具调用；纯分析步骤可没有工具引用。执行器每次按 ID 重新取得当前步骤，避免替换列表后继续修改旧对象。

模型停止输出、单次点击成功或没有抛异常，都不会自动完成步骤。对齐 Codex 后，Craft 默认不再强制进入独立的 `_verify_node`，而是在执行节点中由模型自行核实结果；若配置启用了 `visual_verify=True` 走 `verification_submit({passed, summary, references})`，通过时必须引用本轮最后一次有副作用操作之后成功的只读工具调用 ID，不能把写入动作本身或写入前的旧观察当作验收证据。文字“验收通过”、空回答、缺失结论和验收次数耗尽均不算通过。证据引用的有效性只能证明存在对应观察，业务结论仍由模型结合用户目标判断。

运行记录增加 `executionOutcome`（`completed` / `incomplete`）、`outcomeReason` 和可选 `verification`。只有 `completed` 映射为 `status=succeeded`；未完成沿用 `status=failed, stopReason=incomplete`，无需新增终态。取消、预算耗尽与异常保留原有终态语义。最终总结接收真实执行结果，不覆盖失败状态。

同时，运行时在流式 `delta` 推送与最终响应落盘阶段通过 `_strip_dsml_tool_blocks()` 拦截并剥离模型可能泄露的 `<｜DSML｜...>` / `<｜｜DSML｜｜...>` 协议标签；若整条回复清洗后为空，自动移除该空占位消息，确保 `answerMessageIndex` 仍保留前一条有效回答。`_finalize_node` 提示词亦显式禁止输出工具调用标签。在此基础上，2026-12-11 进一步补齐成熟 Harness 兜底机制：在允许调工具轮次通过 `_extract_dsml_tool_calls`（Fallback Rescue Parser）优先将闭合 DSML 块直接挽救为标准 `tool_calls` 执行，残缺块则剥离并触发最多 2 次格式纠偏；每轮瞬态同步实时 `todos` 状态摘要（State-Injected Context）；为 `run_react_loop` 引入可组合 `stop_gate`（`_todo_completion_gate`），拦截未完成 `todos` 时的空 `tool_calls` 提前退出，超限及存在未完成/失败步骤时确定性判定为 `incomplete`；并对 `JSONDecodeError` 返回精确位置提示供模型自纠。

## 标签页归属与子任务

顶层任务在发送时绑定选定标签页；该页可以是用户手动打开的页面。切换浏览器前台标签页不会自动改变任务工具目标。

DesktopHost 为任务首次绑定、工具创建、工具切换到的标签页维护独占归属。任务切到新页后，旧页仍归该任务，直到任务结束、取消完成或后端重置。其他任务不能注册或切换到这些页面。工具创建页面后立即登记归属，即使后续导航失败也不会留下无主的任务页面。

同一任务的浏览器调用按任务串行化，操作时再锁定目标页面；切换页面检查的是新目标。UI 用任务状态点标记占用的页面。该机制隔离任务之间的页面控制，不隔离登录状态、服务器业务数据，也没有实现人工接管协议；用户手动操作正在执行的页面仍可能影响任务。

本阶段 worker 固定走 Ask 只读路径，不继承父任务技能工作流，也不开放计划、Todo、写操作、导航、搜索开页和递归分发。worker 仅在父工具能力的只读子集中执行，使用独立消息与预算；共享父任务当前页面和 MCP 连接，不是独立浏览器环境。空结果或未完成不会返回 `ok=true`。子任务 ID 不得重复，单批最多 20 个，默认并发 5、上限 8，单 worker 最多 8 次模型请求、180 秒有效时间。并发执行期间通过节流检查点实时将各子任务状态（`queued` / `running` / `succeeded` / `failed`、当前活动、耗时及摘要/错误）同步至 `run.workers`，前端在输入框上方以默认折叠的状态条展示并支持点击展开；Todo 清单同步采用 Codex 风格状态图标与折叠交互。

## 预算、验证与下一步

自动压缩摘要计入所属任务的模型请求次数与诊断记录（`purpose=compaction`），摘要后再次检查剩余请求配额。执行时以短周期检查有效时间，可取消等待中的模型、工具和子任务；授权等待不计入有效时间。超时或取消不能证明外部写操作没有生效，后续需读取核实。

回归覆盖：越权工具名称、第三方分类失效、逐工具授权、Todo 替换后的多步骤完成、缺失验收、子任务空结果及只读范围、页面抢占与释放、摘要计费、等待中的预算取消。配套检查为 Python 单元测试、Node 测试、TypeScript 构建及桌面 smoke。

本轮验证记录：`npm run build` 通过；Python 后端全套 `npm run backend:test` **95 项全部通过**（含 Craft 对齐 Codex、导航/滚动不触发 `mutated_page`、`verification_submit` 报错引导与 DSML 标签泄露防护回归）；前端单元回归（`task-panels`、`turn-view`、`composer`、`side-width`、`execution-view`）**21 项全部通过**。`npm run test:kernel` 对应的专用桌面流程此前已通过，覆盖真实页面的 Craft 执行、Ask 越权拦截、MCP 默认未确认、UI 分类保存、逐工具授权与只读 MCP 执行。界面截图保存在 `artifacts/kernel-mcp-classification.png`，桌面验证摘要保存在 `artifacts/kernel-smoke.json`。

旧的综合桌面 smoke 仍包含旧界面选择器（例如 `.trace-group`），本轮运行未通过；它与本轮专用桌面验证分开记录，不能据此声称所有旧版 UI 测试已通过。后续需统一同步综合 smoke 的界面断言。

后续先补人工接管与恢复时重新读取页面，再设计拥有独立标签页的浏览器 worker 和子任务状态展示。ToolSearch、长期记忆、本地执行与文档交付、大屏专用编排保持后续阶段，不在本轮扩大范围。
