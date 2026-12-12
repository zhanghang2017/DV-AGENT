# UI 组件开发规范

## 下拉选择器（Dropdown）

- **禁止使用原生 `<select>` 标签**：原生 `<select>` 在 Windows / Electron 环境下会弹出系统默认白底蓝框菜单，与工作台视觉风格及无障碍交互不一致。
- **统一采用设置页 `.ui-picker` 规范**：所有下拉选择控件必须使用与设置页一致的自定义下拉结构，并复用 [dropdown.js](file:///d:/DV-AGENT/src/ui/dropdown.js) 的 `bindDropdown()`：
  1. 容器使用 `.ui-picker`（表单内可附加 `.editor-picker`，书签弹窗/列表可附加 `.bookmark-picker` / `.bookmark-move-picker`）。
  2. 触发器使用 `<button type="button" class="ui-picker-trigger">`，内部包含 `<span class="source-label"></span>` 与 `<span data-icon="chevronDown"></span>`。
  3. 菜单容器使用 `<div class="ui-picker-menu" role="menu" hidden>`，选项使用 `<button type="button" role="menuitemradio" aria-checked="false" tabindex="-1" data-value="...">`，内部包含 `<span class="source-label">...</span>` 与 `<span class="source-check"></span>`。
  4. 动态渲染列表（如重渲染列表项）调用 `bindDropdown()` 时，应传入 `AbortSignal`（`{signal}`）并在重渲染前中止旧控制器，防止全局 `document` 监听泄漏；若仅更新菜单内选项 DOM，调用返回的 `refresh()` 同步选项列表。

## 任务面板与流式输出规范

- **Todo 与 Worker 面板（[task-panels.js](file:///d:/DV-AGENT/src/ui/task-panels.js)）**：
  - 仅在存在 `todos` 或 `plan.status === 'pending'` 时渲染完整的 `.todo-panel` 卡片（`任务清单` / `待确认执行计划`）。
  - 仅有活跃节点状态（`graphNode`）而无任务清单时，使用 `data-status-only="true"` 的轻量单行动画提示（`.todo-status-line`），不得复用任务清单卡片外框或“当前状态”标题。
  - 并发子任务面板（`#worker-panel`）默认折叠于输入框上方，点击可展开查看各子任务状态、耗时与输出摘要。
- **流式增量 DOM 复用**：`renderTodoPanel()` 与 `renderWorkerPanel()` 必须通过 `patchTodoPanel()` / `patchWorkerPanel()` 进行 keyed 增量 DOM 复用，仅在状态变化时更新 `.status-icon-slot` 内图标，避免重建带有 `.is-spinning` CSS 动画的 SVG 节点；图标槽位使用固定尺寸与 `overflow: hidden; contain: layout size style` 隔离旋转包围盒，防止滚动条闪烁。
- **工作过程折叠（[turn-view.js](file:///d:/DV-AGENT/src/ui/turn-view.js)）**：流式运行期间与完成后默认保持过程折叠（`open = false`），仅在摘要行实时展示当前阶段/正在执行的工具、耗时与工具计数（如 `正在执行 web_search · 12s · 1 次工具`），完成后收口为 `Worked for ... ›`（保留用户手动 `toggle` 优先级）；无工具与思考过程的纯单轮问答隐藏折叠块。
