# UI 组件开发规范

## 下拉选择器（Dropdown）

- **禁止使用原生 `<select>` 标签**：原生 `<select>` 在 Windows / Electron 环境下会弹出系统默认白底蓝框菜单，与工作台视觉风格及无障碍交互不一致。
- **统一采用设置页 `.ui-picker` 规范**：所有下拉选择控件必须使用与设置页一致的自定义下拉结构，并复用 [dropdown.js](file:///d:/DV-AGENT/src/ui/dropdown.js) 的 `bindDropdown()`：
  1. 容器使用 `.ui-picker`（表单内可附加 `.editor-picker`，书签弹窗/列表可附加 `.bookmark-picker` / `.bookmark-move-picker`）。
  2. 触发器使用 `<button type="button" class="ui-picker-trigger">`，内部包含 `<span class="source-label"></span>` 与 `<span data-icon="chevronDown"></span>`。
  3. 菜单容器使用 `<div class="ui-picker-menu" role="menu" hidden>`，选项使用 `<button type="button" role="menuitemradio" aria-checked="false" tabindex="-1" data-value="...">`，内部包含 `<span class="source-label">...</span>` 与 `<span class="source-check"></span>`。
  4. 动态渲染列表（如重渲染列表项）调用 `bindDropdown()` 时，应传入 `AbortSignal`（`{signal}`）并在重渲染前中止旧控制器，防止全局 `document` 监听泄漏；若仅更新菜单内选项 DOM，调用返回的 `refresh()` 同步选项列表。
