# UI 组件开发规范

## 桌面端问询卡片

- `ask_user` 使用独立 `.interaction-card` 样式，不复用权限卡片 `.permission`；避免通用直系子元素布局规则把题目与选项变成横排。
- 题目、全宽选项、补充回答纵向排列；题目可换行，每个选项采用约 32px 高的无边框单行列表，标题与说明同行，超长文本省略并通过悬停查看完整内容。多题切换保留已填答案。正文独立滚动，底部导航与提交操作保持可达。
- 单选／多选保留原生语义，整行可点击，选中与键盘焦点可见。选择后由用户显式提交；提交失败保留答案并允许重试。
- 使用 `node scripts/run-smoke.mjs --ask-user` 验证真实 Electron 布局与交互。

## 下拉选择器（Dropdown）

- **禁止使用原生 `<select>` 标签**：原生 `<select>` 在 Windows / Electron 环境下会弹出系统默认白底蓝框菜单，与工作台视觉风格及无障碍交互不一致。
- **统一采用设置页 `.ui-picker` 规范**：所有下拉选择控件必须使用与设置页一致的自定义下拉结构，并复用 [dropdown.js](file:///d:/DV-AGENT/src/ui/dropdown.js) 的 `bindDropdown()`：
  1. 容器使用 `.ui-picker`（表单内可附加 `.editor-picker`，书签弹窗/列表可附加 `.bookmark-picker` / `.bookmark-move-picker`）。
  2. 触发器使用 `<button type="button" class="ui-picker-trigger">`，内部包含 `<span class="source-label"></span>` 与 `<span data-icon="chevronDown"></span>`。
  3. 菜单容器使用 `<div class="ui-picker-menu" role="menu" hidden>`，选项使用 `<button type="button" role="menuitemradio" aria-checked="false" tabindex="-1" data-value="...">`，内部包含 `<span class="source-label">...</span>` 与 `<span class="source-check"></span>`。
  4. 动态渲染列表（如重渲染列表项）调用 `bindDropdown()` 时，应传入 `AbortSignal`（`{signal}`）并在重渲染前中止旧控制器，防止全局 `document` 监听泄漏；若仅更新菜单内选项 DOM，调用返回的 `refresh()` 同步选项列表。

## 跨网页视图的确认框

- 停靠侧栏的历史删除确认使用覆盖整个窗口的 `WebContentsView`，与网页视图的绘制顺序由主进程管理。AI 浮窗内使用同主题的 HTML 对话框。
- 删除确认默认聚焦「取消」。用户取消后恢复触发项的焦点，触发项已移除时聚焦历史搜索框。

## 任务面板与流式输出规范

- **任务卡片（[task-panels.js](../src/ui/task-panels.js)）**
  - 任务清单在对话底部、输入区上方显示，任务标题单行省略，悬停可查看全文。清单默认展开，列表随内容增高，主任务结束后隐藏。待确认计划在清单内提供反馈和确认操作，仅有 `graphNode` 时显示阶段状态。
  - 子任务卡片直接显示在对应回复的工作过程与正文之间。展开单张卡片可查看描述、最近 5 条执行活动与结果摘要或错误。当前批次还有排队或运行中的子任务时展示卡片，整批结束或主任务停止时隐藏。
- **流式增量 DOM 复用**。使用 `patchTodoPanel()` 和 `patchWorkerPanel()` 按任务 ID 复用节点，仅在状态变化时更新图标。图标槽位使用固定尺寸和 `overflow: hidden; contain: layout size style`，避免旋转动画造成滚动条闪烁。
- **输出指示**。当前回复生成正文时，在正文与产物之间显示居中的三点动画。转入等待、工具调用或结束时隐藏。系统启用减少动态效果时使用静态圆点。
- **主流程进度**。运行期间显示当前阶段、整轮耗时与工具计数，例如 `正在搜索网页 · 本轮 12s · 1 次工具`。下方最多显示 3 条最近结束的工具活动，连续同类成功调用合并计数，失败和超时单独显示。点击「完整过程」查看已有详情。实时摘要在结束后隐藏，过程的展开状态尊重用户操作。
