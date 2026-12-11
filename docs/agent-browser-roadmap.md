# DV-AGENT 演进规划：个人 AI 浏览器 × WorkBuddy 级桌面智能体

> 2026-12-11 更新：Phase 1 执行内核兜底（`stop_gate`、State-Injected Todo、DSML Rescue Parser）及 Phase 3 剩余能力（受控产物工作区与 `artifact://` 预览、Artifact 成果交付卡片、PDF/Word/Excel/PPT 文档读写 `doc_read`/`doc_write`、`workspace_exec` 受控执行）已实现并通过前后端单元回归。人工接管、独立页面 worker、ToolSearch 与长期记忆保持后续 Phase 4 阶段。详见 [架构审查与执行内核](execution-kernel.md)。下方 Phase 列表保留目标分组，不代表每项仍未开始。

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

| 能力域 | DV-AGENT 0.4.0 现状 | 差距（需要新增） |
|---|---|---|
| **网页感知与交互** | 已有 iframe/Shadow DOM、等待、弹窗记录、真实输入/拖拽/上传与标注截图 | 持续验证复杂页面兼容性；人工接管与恢复 |
| **日常浏览器壳** | 多标签页、Bing 搜索、下载、沙盒、历史、书签、地址栏联想、页内查找与右键菜单 | 多搜索引擎、多 Profile 与日常体验完善 |
| **本地执行与交付** | 内置 Filesystem MCP（仅文件读写） | **受控本地 Shell/脚本执行**、**PDF/Word/Excel/PPT 解析与生成**、对话内 **Artifact 成果交付卡片** |
| **任务规划与模式** | Ask/Plan/Craft、实时 Todo、MCP 分类、运行时权限检查、结构化 Craft 验收与任务页面归属 | 中断接续和 **Human Takeover（人工接管）** |
| **扩展与上下文效率** | 全量工具直传模型；`parallel_tasks` 固定只读；自动摘要计入配额 | **ToolSearch（工具延迟加载）**、独立页面的 **Deep Research**、**长期记忆系统**、操作录制转 `SKILL.md` |

---

## 3. 分阶段实施路线图

### Phase 1：网页感知与稳定性跃升（P0 - 个人浏览器 & 智能体共同底座）

解决当前 `src/desktop/browser-tools.ts`“读不到 `iframe`、等不到异步加载、弹窗卡死、复杂表单点不动”的问题：

1. **新增 `browser_wait` 等待原语**（`src/desktop/browser-tools.ts`）
   - 支持等待 `selector`（`visible` / `hidden`）、`text` 出现、`urlIncludes` 跳转、或受限延时 `ms`，并响应 `AbortSignal` 随时中断。
2. **`iframe` 与 Shadow DOM 穿透读取**（`src/desktop/browser-tools.ts`、`src/desktop/tabs.ts`）
   - 遍历 `wc.mainFrame.frames` 采集同源/跨域子 Frame 的可交互元素，为 `ref` 绑定 `frameId`。
   - 递归穿透 `element.shadowRoot`，并补充返回 `disabled`、`checked`、`selected`、`expanded`、`rect`、`inViewport` 与 `<select>` 候选项。
   - 新增 `browser_select_option`；扩展 `browser_scroll` 支持按 `ref` 在内部滚动容器中滚动及横向滚动。
3. **JS 弹窗拦截与安全边界**
   - 拦截 `alert` / `confirm` / `prompt`，防止阻塞渲染进程，将弹窗内容结构化记录并返回给 Agent。
   - 在 `packages/ai/dv_agent/runtime.py` 对 `browser_read` / `browser_eval` 内容包裹随机 `nonce` 边界标记，强化 Prompt Injection 防护。

---

### Phase 2：日常个人 AI 浏览器体验完善（P1 - 浏览器壳与 CDP 拟真交互）

1. **现代浏览器基础功能**（`src/desktop/`、`src/ui/`）
   - **历史记录与书签**：在 `node:sqlite` 新增 `browser_history` 与 `bookmarks` 表；地址栏右侧增加收藏按钮，侧栏/弹窗支持历史检索与清理。
   - **Omnibox 地址栏智能联想**：输入时匹配历史记录、书签与已打开标签页。
   - **高频页面操作**：`Ctrl+F` 页内查找（`webContents.findInPage`）、右键上下文菜单（新标签打开、复制、检查元素 DevTools）、页面缩放、多搜索引擎配置。
   - **多 Profile 身份隔离**：支持切换不同的 `persist:browser-<id>` 分区，实现工作/个人/多账号并行登录。
2. **CDP 级拟真交互与视觉增强**（`src/desktop/browser-tools.ts`、`browser-screenshot.ts`）
   - 基于 `webContents.debugger` 新增 `browser_hover`、`browser_mouse`（坐标点击/双击/右键）、`browser_drag`、组合键（`Ctrl+A`/`Ctrl+V` 等）及原生 `<input type="file">` 上传（`DOM.setFileInputFiles`）。
   - `browser_screenshot` 增加 `annotate: true`（Set-of-Mark 编号标注截图），操作后自动附带 URL 变化与 Console/Network 错误摘要。

---

### Phase 3：WorkBuddy 级智能体内核与工作台（P1 - 从“问答”到“交付”）

1. **Ask / Plan / Craft 三模式 + 统一 Plan-and-Execute 状态机 + 可视化 Todo 面板**（`packages/ai/dv_agent/state_machine.py`、`runtime.py`、`src/ui/`）
   - **Ask 模式**：入口直通 `qa_node`，仅允许已确认的只读工具，快速解答与页面总结；当前 `browser_search` 会创建并切换任务目标，不在只读工具集中。
   - **Plan 模式**：经过 `planner_node` → `await_confirm`（等待用户点击“开始执行”）→ `executor_node`，`replanner_node` 仅在异常时被动唤醒，关闭多轮视觉微调。
   - **Craft 模式**：开启 `planner_node`（自动推进，简单问答可直通）→ `executor_node` + 主动 `replanner_node`（支持 3 次重试退化熔断）+ `visual_verify_node`（网页变更后视觉核对）+ `finalize_node`（预留 `artifact_landing` 扩展口子，待 Phase 3B 接入 `.md` 报告落盘或固化为 `SKILL.md`）。
2. **受控本地 Shell 与脚本执行工具（`workspace_exec`）**
   - 在授权确认与超时/Job Object 约束下，允许在工作目录运行 Python/Node/PowerShell 脚本（如批量处理数据、运行自动化脚本、Git 操作），与现有 Filesystem MCP 形成闭环。
3. **多格式文档读写、受控产物预览与成果交付卡片（Artifacts）**
   - **统一产物工作区与读写原语**：先落地受控产物目录（`<profile>/artifacts/<chatId>/`）的文本/网页产物写入与读取（`.html` / `.css` / `.js` / `.md` / `.json`），再在同一工具契约下集成 PDF、Word（`.docx`）、Excel（`.xlsx`）、PPT（`.pptx`）解析与生成能力，替代借用 `browser_eval` 向外部空白页注入大段 HTML/CSS 的临时做法。
   - **受控本地预览通道**：通过 Electron 自定义特权协议（如 `artifact://`）或仅映射受控产物目录的本地预览端点，供 `browser_open` / `browser_navigate` 直接打开生成的 HTML 页面进行渲染与 `browser_screenshot` 视觉核对。
   - **成果交付卡片（接通 `artifact_landing`）**：接通状态机预留的 `artifact_hook` 与 `run["artifacts"]`，当 Agent 生成报告、网页、表格、演示文稿或脚本时，在聊天界面渲染独立的 **成果交付卡片**（支持内置浏览器预览、系统默认打开、在资源管理器定位）。

---

### Phase 4：规模化协作、记忆与人机协同（P2）

1. **ToolSearch（工具延迟加载）**（`packages/ai/dv_agent/runtime.py`）
   - 当启用多个 MCP 服务导致工具总数过多时，默认仅暴露核心工具 + `tool_search` 元工具，按需检索并激活外部工具定义，降低上下文占用与误选率。
2. **Deep Research 与专家团队模式（Expert Teams）**
   - 升级 `parallel_tasks`：支持分配隔离的只读标签页或抓取上下文并发调研多个网页，自动生成带引用来源的研究报告；支持预设专家角色（如研报分析、代码/前端助手、运营数据整理）。
3. **三层记忆系统与 Skill 沉淀**
   - 短期对话上下文（已有 + `/compact`）+ 任务工作区状态（Todo/Notes）+ 长期记忆（`memories` SQLite 表：用户偏好、常用网站操作规范，支持用户查看与删除）。
   - 支持将浏览器操作流程一键录制/总结为 `SKILL.md`。
4. **Human Takeover（人机接管）与断点续跑**
   - 遇到验证码、扫码登录、2FA 时暂停计时并高亮提示用户手动完成，完成后一键继续原任务；支持从安全检查点恢复中断任务。

---

## 4. 关联架构文档

- **Harness 运行时架构（四层熔断、自适应上下文与并发隔离）**：详见 [harness-architecture.md](file:///d:/DV-AGENT/docs/harness-architecture.md)
- **多子智能体（Multi-Subagent）与任务分发规划**：详见 [multi-subagent-architecture.md](file:///d:/DV-AGENT/docs/multi-subagent-architecture.md)
