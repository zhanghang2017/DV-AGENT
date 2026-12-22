# DV-AGENT 产品架构与工程设计原则

> 目标：把 DV-AGENT 打造成**成熟的通用 AI 浏览器产品**，而非针对单点问题打补丁的脚本集合。

---

## 1. 先对标成熟通用产品，再做设计（Benchmark First）

- 在实现任何新功能、修复体验问题或响应新需求前，必须先调研并参考市面上成熟通用产品的主流设计方案与已知教训（例如 Chrome、Arc / Dia、Perplexity Comet、OpenAI ChatGPT Atlas、Claude / Operator 等）。
- 思考“成熟通用产品会如何系统性地处理这一类场景”，避免局限于眼前单个页面、单个报错或单次用例。

---

## 2. 架构师全局视角（Systemic Design）

- 不只解决当前一个点的表象，必须从系统边界、数据模型、生命周期、并发隔离、安全模型与未来演进（例如本地单机向云端同步演进、多身份分区、多窗口/无痕隔离）进行统一设计。
- 新增表结构、IPC 协议、工具接口或状态机流转时，确保命名、职责划分与扩展边界清晰且正交，避免隐式耦合。

---

## 3. 机制优先，拒绝提示词打补丁（Code & Contract Over Prompt Patching）

- **工具契约自洽**：工具的默认行为必须符合人类直觉（例如“打开网站”默认前台激活并展示给用户），且返回值直接闭合关键状态（如 `tabId`、`url`、`title`、`active`），让模型自然得知结果，避免迫使模型额外发起探测性调用。
- **环境上下文注入（Ambient Context）**：运行时应主动向模型提供必要的轻量环境状态（如当前页签与已打开标签页摘要），消灭盲探式工具调用；同时保持系统提示词稳定以保护 Prefix Cache。
- **代码层兜底隔离**：工作区隔离、用户页签防覆盖、授权校验、预算与循环保护等确定性边界必须由代码强制执行，**严禁**靠在系统提示词中不断追加“遇到 A 禁止调用 B / 必须先做 C”等脆性微操条款来掩盖设计缺陷。
- **系统提示词保持精简**：仅保留通用角色定位、清晰的能力分工与安全底线。

---

## 4. 体验一致性与验证闭环

- UI 组件、下拉选择、弹窗与素雅风格严格遵循 [ui-conventions.md](./ui-conventions.md)。
- 核心逻辑、桌面端工具与 Python 执行内核改动必须配套自动化测试，并经过构建（`npm run build`）与后端测试（`npm run backend:test`）验证后方可交付。

## 5. 官方 Playwright MCP 浏览器自动化边界

- 浏览器自动化工具统一由固定版本的官方 `@playwright/mcp`（当前锁定 `0.0.88`）通过内置 MCP 服务注册表（`BuiltinMcpRegistry`）动态发现并按 `protocol="mcp"` 统一托管；模型能力集中仅保留这一套官方浏览器自动化工具与少量产品独立能力（`web_search`、`web_fetch`、`readImage`），禁止重复维护自研 DOM 自动化工具或平行 JSON Schema。
- 生产环境禁止暴露无认证的全浏览器 `--remote-debugging-port`；`DesktopHost` 通过受保护的进程内 `ProtectedElectronCdpBridge`（基于 `webContents.debugger` 与 256-bit 随机令牌认证）和 Host-scoped `BrowserContext` 托管官方 MCP 会话，严格按权威 `targetId` 绑定目标页签，关闭 `allowUnrestrictedFileAccess`，屏蔽 `browser_run_code_unsafe`，并在宿主层统一执行按操作细分的标签页权限、文件隔离与高危上传确认、敏感输出脱敏、以及基于生命周期（非固定计时器）的取消隔离机制。
- 任意页面 JS（`browser_evaluate`）及外部 MCP 返回的文本/JSON 均为不可信数据，不能替代宿主可信执行阶段、视觉对比或读回证据；已开始执行的操作不得自动换引擎或重试。
