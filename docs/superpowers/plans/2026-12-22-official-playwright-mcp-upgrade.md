# DV-AGENT 官方 Playwright MCP 接入与自研浏览器工具退役升级计划

> 执行人员按阶段实施、测试和提交。可使用 superpowers:executing-plans 或 superpowers:subagent-driven-development。每个阶段的验收条件均以真实运行结果为准。

**目标**：直接复用官方 `@playwright/mcp` 的工具发现、参数契约、浏览器自动化和返回值，降低 DV-AGENT 的维护成本与模型工具选择成本。

**架构**：通过现有 MCP 调度体系向模型提供唯一一套官方浏览器自动化工具。DesktopHost 管理授权、浏览器资源、任务作用域及用户接管。Agent Python 管理通用任务编排、资源与交付证据。

**技术栈**：Electron、TypeScript、Python、现有 MCP SDK、经过验证并锁定版本的官方 `@playwright/mcp`。

**设计依据**：`docs/architecture-principles.md`、`docs/playwright-integration-plan.md`、2026-12-22 阶段 0–5 整体 Review 以及本计划。此前计划中的 Playwright SDK 自研适配层由本计划所述官方 MCP 路线替代。

## 1. 架构决策

```mermaid
flowchart TD
    U[用户与任务] --> A[Agent Python]
    A --> R[通用 Tool Registry / MCP 调度]
    R --> H[DesktopHost 授权与任务会话管理]
    H --> M[官方 Playwright MCP]
    M --> B[受控浏览器会话]
    R --> O[其他通用 MCP 与技能]
    H --> E[通用浏览器状态与资源证据]
    E --> A
```

| 层级 | 职责 |
|---|---|
| 官方 Playwright MCP | 工具 Schema、快照、元素引用、定位、等待、输入、截图、页面 JS、上传、标签页操作 |
| DesktopHost | 权限、任务与浏览器身份关联、并发控制、资源隔离、取消、用户交接、连接生命周期 |
| Agent Python | MCP 工具路由、任务计划、子任务能力分配、效果确认、媒体管理、交付验收 |
| Electron UI | 用户浏览器体验、标签页及用户操作、状态展示 |
| 外部技能及应用 | 各自领域的操作方法和数据结构，由用户自行安装或连接 |

### 全局约束

- 浏览器自动化工具由官方 MCP `tools/list` 发现，参数按照该固定版本的 `inputSchema` 原样传递，调用通过官方 `tools/call`。通用的 MCP 工具名称命名空间可以用于规避冲突。
- 模型能力集中仅有一个官方浏览器工具来源。清理自研 `browser_*` 自动化工具 Schema、别名及重复执行路径。官方同名工具（例如 `browser_click`）来源必须是官方 MCP。
- 产品层保留用户接管、授权、通用研究证据、Web 搜索和 HTTP 获取等独立能力，明确其职责和工具来源。
- 官方组件保持未修改的上游实现，版本固定且随安装包提供。离线启动和正常调用禁止临时下载运行时依赖。
- 模型与未授权 MCP、技能、代码执行环境均不得取得浏览器级连接凭证。仅依靠工具过滤、随机端口或 MCP origin/file 配置无法形成完整安全边界，必须在会话、网络和进程资源层验证隔离。
- 当前 Electron 嵌入浏览器能否安全接入官方 MCP 需要实际验证。若验证失败，选用官方 MCP 管理的独立受控浏览器作为执行宿主，重新接入产品的浏览器界面和状态。禁止以重新编写自动化工具作为默认回退方案。
- DataView 技能、SDK 及 Figma 等任何外部平台均属于可选的外部测试应用或技能。DV-AGENT 代码、测试夹具、系统提示词、工具选择和状态模型不得依赖这些应用的方法、组件名称或产品身份。已有独立技能及连接器内部的领域实现按其自身职责保留。
- 每次调用开始后固定执行会话。禁止跨后端自动重试已经发出的操作。权限与执行效果分别记录，未知状态通过证据处理。

### 本次重点回归风险

1. 同 URL 多标签页、同时运行的多个聊天和多个 profile 是否串页，尤其是 `browser_tabs` 通过序号选择时。
2. 取消、超时、MCP 服务退出后，异步网页写入是否仍在继续，下一任务是否提前获得控制权。
3. 截图仅返回文件、图片内容分片、以及路径穿越或客户端重启时的附件读取。
4. iframe 导航、高危提交、文件选择器及共享只读页是否能绕过确认或资源隔离。
5. 官方工具新增或 Schema 变化、历史会话存在旧工具调用时，是否造成重复能力、错误恢复或盲目授权。

## 2. 文件职责与迁移边界

| 文件或模块 | 处理方式 |
|---|---|
| `src/desktop/playwright-provider.ts` | 以官方 MCP 会话托管模块替代，成功切换后删除 SDK 后端 |
| `src/desktop/playwright-tools.ts` | 删除自研自动化实现及空 Schema 列表 |
| `src/desktop/browser-tools.ts` | 删除重复自动化定义与分派；将仍有调用方的 Web 搜索、HTTP 获取、产品导航和文件授权职责迁至对应既有模块 |
| `src/desktop/host-browser.ts`、`host.ts` | 收敛为产品授权、会话租约、用户接管、执行状态和资源交付机制 |
| `src/desktop/main.ts`、`tabs.ts`、`browser-navigation.ts` | 调整生产宿主、浏览器生命周期及 UI 状态同步；移除无认证的生产调试端口 |
| `src/desktop/backend.ts` | 使用现有 Host RPC 传输已验证的工具结果及执行阶段 |
| `packages/ai/dv_agent/mcp_client.py`、`mcp_service.py` | 复用工具发现、调用、取消及错误处理，受托管的 MCP 由权威会话分派 |
| `tool_registry.py`、`tool_policy.py` | 按工具来源与受信能力元数据注册和授权，清理旧工具名硬编码 |
| `browser_state.py`、`browser_tools.py`、`tool_executor.py`、`visual_compare.py`、`media.py`、`state_machine.py` | 消费可信运行结果、图片资源、页面身份和交付证据；清理旧自动化传输协议 |
| `tests/playwright-integration.test.mjs`、`tests/host.test.mjs`、`tests/backend.test.mjs`、`tests/phase4b-tabs-and-extract.test.mjs` | 改成通过官方 MCP 的真实调用入口验证功能 |
| `scripts/browser-eval-smoke.cjs`、`scripts/screenshot-smoke.cjs`、`scripts/research-smoke.cjs`、`scripts/electron-smoke.cjs` | 修复所有旧调用入口并保留验收语义 |
| `package.json`、`package-lock.json`、`scripts/build-mcp.mjs`、builder 配置 | 锁定依赖、提供离线运行与打包资源 |

## 3. 阶段 0 — 官方 MCP 选型与浏览器宿主验证（P0）

**文件**：新增 `tests/official-playwright-mcp.test.mjs`，复用 `tests/helpers/playwright-electron-harness.cjs`，新增 `docs/official-playwright-mcp-validation.md` 记录证据。

- [ ] 从官方发布版本选择固定版本并进行兼容试验，记录 npm 版本、完整锁文件依赖和实际 `tools/list` 结果。工具清单以安装版本为准。
- [ ] 使用临时独立浏览器和标准测试网页，通过真实 MCP stdio 会话执行 `initialize`、分页 `tools/list` 与 `tools/call`。验证普通表单、延迟 DOM、Canvas、iframe、全页及局部截图、上传、标准网页 JS。
- [ ] 用实际 Electron WebContentsView 和两个 profile、三个标签页（其中两个 URL 相同）验证官方 MCP 会话能否由宿主权威目标标识绑定。覆盖前后台切换、弹窗、新建/关闭标签页、导航和渲染进程重建。严禁使用 URL 或当前列表位置推断目标。标签页索引只有在受控会话内与宿主身份核对后才可用。
- [ ] 验证 `browser_tabs` 的 list/new/select/close 行为是否能被限制在已经授权的会话范围，并同步 Electron 或候选宿主的 UI。确认所有公开调用均不能发现或访问其他 profile、主窗口及未授权页面。
- [ ] 对比官方 MCP 自主管理浏览器、受控 CDP 接入及其他官方支持的连接方式，实测连接断开对用户页面、持久化登录、Cookie、文件、下载、人工操作的影响。使用临时测试账号及本地页面。
- [ ] 验证官方工具对旧能力的覆盖。记录网页 JS 的 Promise/JSON、iframe、文件选择器及必要的页面内文件使用方式、截图内容和文件输出。对不匹配的外部能力明确记录官方使用方式或产品限制，避免重新补齐整套自研工具。
- [ ] 测试未授权连接、跨会话读写、运行中的关闭/取消、iframe 来源变化和资源凭证可见性。官方若无法强制单页隔离，验证独立受控浏览器会话方案。
- [ ] 撰写选型结论，注明可用、受限、失败的能力及生产宿主选择。至少一种方案通过授权及稳定性验收后进入阶段 1；否则针对浏览器宿主设计调整，继续技术验证。

**验收**：`node --test tests/official-playwright-mcp.test.mjs` 中官方协议、真实网页和选定宿主全部通过；记录方案决策、证据及失败项。当前项目仅有 SDK 集成测试通过，官方 MCP 的兼容性不能沿用其结论。

**提交建议** `test(browser): 验证官方 Playwright MCP 与浏览器宿主边界`

## 4. 阶段 1 — 官方 MCP 托管、权限与任务生命周期（P0）

**文件**：新增 `src/desktop/browser-mcp-host.ts`（或归入已有 MCP 托管模块）；修改 `host.ts`、`host-browser.ts`、`main.ts`、`tabs.ts`、`backend.ts`、MCP 运行配置。

**接口约定**：复用仓库现有 Host RPC、MCP Client、runId、profileId、tabId 和页面 revision。内部会话记录包含权威身份、官方会话引用、可操作资源范围、执行状态及取消信号；模型仅看到工具定义和可安全使用的页面标识。

- [ ] 编写 Host 测试，固定未授权目标、同 URL 多页、跨 profile、两个并发聊天、共享只读标签页以及授权等待期间导航/撤权。先运行并确认测试能发现缺陷。
- [ ] 在官方 MCP 连接和调用入口建立会话租约，确保目标身份以 Host 资源为准。使用现有 `withTabLock`、授权和任务资源管理机制。所有 `tools/call` 在授权成功后重新校验目标和运行状态。
- [ ] 将官方 MCP 启动与连接配置放入受信托管层。去除 `main.ts` 中无认证的全浏览器生产调试端口；如官方接入需要调试连接，必须由选定的受控环境保证访问范围。锁定实际可接入的会话和进程身份。
- [ ] 官方工具目录通过通用的安全策略发布。按来源、操作类型及资源作用域授权；工具 annotation 只作为元数据，Host 不信任模型提供的风险标签。默认不注册具备任意服务器代码执行的 `browser_run_code_unsafe`，若版本中存在其他等效能力同样按权限隔离。网页内 `browser_evaluate` 按可能写入的操作授权。标签管理和跨域 frame 访问由实际资源范围约束。
- [ ] 复用关键操作确认与受控文件服务。对于能够确定的敏感提交、文件上传、来源改变及人工接管，建立确认与不可变授权对象。若无法通过官方可用接口可靠判断提交前后的目标与表单内容，按可能产生外部副作用的操作进行保守授权，或者能力范围限制；避免复建 DOM 自动化。
- [ ] 处理密码、OTP 等敏感内容，复用现有敏感数据防护及用户接管。使用官方提供的秘密配置和输出能力时验证真实效果，对未能保证安全的会话或输出执行策略限制。避免将任何敏感材料直接写入日志、提示词、普通模型上下文。
- [ ] 定义执行阶段 `not_started`、`completed`、`failed`、`unknown`，通过 Host RPC 一致传送。区分尚未发送、发送后未确认及可信完成。执行阶段必须由宿主提供。
- [ ] 取消后使用官方 MCP 取消、调用等待或终止受控会话等已验证机制。若远端操作可能仍运行，保留资源租约或将会话隔离至确认状态；结果未知时触发已有不确定操作恢复流程。验证释放期间连接完成、服务崩溃、并发释放及关闭页面等情况，禁止提前复用页面。
- [ ] 记录真实协议测试的调用、权限及状态链路，验证用户已登录的持久会话和独立临时工作会话都按既定策略处理。

**验收**：Host 测试和官方 MCP 实际集成测试通过。没有越权调用、取消后的迟到写入侵入其他任务、静默恢复未知操作或未清理的连接。

**提交建议** `feat(browser): 托管官方 MCP 会话与浏览器权限生命周期`

## 5. 阶段 2 — 唯一官方工具目录与通用 Agent 路由（P0）

**文件**：`mcp_client.py`、`mcp_service.py`、`tool_registry.py`、`tool_policy.py`、`app.py`、`backend.ts`、`main.ts`、现有技能路由和子任务能力分配模块。

- [ ] 编写协议测试 `test_browser_mcp_catalog_is_single_source`：已注册浏览器工具 Schema 与固定版本 `tools/list` 对应；同名冲突通过通用命名空间处理；模型工具列表不存在旧自动化定义与官方能力重复。
- [ ] 复用 `MCPManager.tools()` 和 `McpInvocationService.register_tools()` 的通用注册机制，为托管 MCP 提供 Host 的目标会话调用链路。不得为浏览器手工定义一套平行 JSON Schema。
- [ ] 调整 `main.ts` 启动 BackendBridge 时的 `browserTools` 参数及动态目录更新机制，保留仍有独立产品职责的工具。官方工具覆盖的旧定义退出模型可见集合。身份和运行范围由宿主注入，不要求模型自行携带内部凭据和选定目标 ID。
- [ ] 使用通用能力元数据以及宿主已验证的授权策略，完成只读、写入、执行、导航、文件和生命周期等能力分配。现有工具延迟加载/搜索机制仅在具有真实任务相关性时按官方描述选取工具，禁止为具体外部应用维护工具名路由或关键词列表。
- [ ] 子任务继承明确分配的能力、资源租约及预算。研究子任务只获准访问授权来源，执行子任务按授权获得写入能力。跨会话及跨任务工具调用统一走同一机制。
- [ ] 替换 Agent 调用旧 `browser_read`、`browser_eval`、`browser_screenshot`、`browser_select` 等接口的生产路径。视觉验收如需内部截图，使用同一个官方 MCP 工具的内部调用并与同一资源租约关联。保留 Web 搜索、HTTP Fetch、用户交互等独立能力。
- [ ] 更新工具文档、通用提示词及历史消息处理。新任务使用官方工具名称和发现的 Schema，旧记录保留展示能力；旧未完成运行标记为需要重新评估当前状态，禁止自动按旧工具参数重放。
- [ ] 验证新增的官方工具在安全策略尚未识别时按未知能力处理；新版本工具目录变化时自动发现，但需要通过安全契约验收后才能发布。

**验收**：真实模型请求的工具列表只有官方浏览器目录；普通网页、资料查询、写入子任务、人工接管及安装外部技能的任务均通过同一套调度机制。无业务平台名称进入通用核心的分支决策。

**提交建议** `refactor(agent): 统一使用官方 MCP 浏览器工具目录`

## 6. 阶段 3 — MCP 资源、视觉与效果证据统一（P0）

**文件**：`media.py`、`browser_tools.py`、`browser_state.py`、`tool_executor.py`、`visual_compare.py`、`state_machine.py`、`uncertain_action_tools.py`、Host 附件及结果处理模块。

**契约**：在内部可信工具结果中保留 `source`、`runId`、目标资源标识、页面 revision、`executionState`、MCP `content` 和已注册资源引用。网页及 MCP 自身的用户内容只能作为未受信数据，不能覆盖 Host 元数据。

- [ ] 编写真实截图跨层测试 `test_official_mcp_screenshot_reaches_model_and_visual_compare`，通过 `browser_take_screenshot` 调用取得图片，断言模型视觉消息包含图像且视觉比较能解码；若固定版本返回文件引用，同一测试必须通过受控文件资源加载路径。文件读取失败须明确报告，禁止无图像时标记视觉上下文已加载。
- [ ] 统一处理 MCP 标准文本、图片、资源引用和结构化内容。对于可访问文件使用既有附件服务验证路径、大小、MIME、资源所有者及任务范围。图片内容进入 `RunMediaBuffer`，历史记录只保留允许持久化的资源标识和元数据；保留原始图像和模型缩放关系。
- [ ] 截图绑定权威标签页/执行页面与页面版本，保持原始参考图、当前截图和局部视觉目标的独立身份。视觉门禁仅在任务明确需要视觉证据时启用；普通问答、检索及文本任务直接使用其各自完成条件。
- [ ] 删除 Python 自研 JS 写入名称正则作为确定效果的依据。任意网页 JS 及外部 MCP 输出的 `{applied:true}`、`{ok:false}`、`{changed:false}` 只能表达调用方报告；由可信工具执行阶段、受信结构化证据及后续读回确认效果，无法判断时保留 unknown。已确认只读的能力可保留视觉证据。
- [ ] 页面确实变化、导航、目标关闭、资源版本变化时，根据已受信范围使相关证据失效。视觉目标缺失、文件 A 改为 B、相同图片重复加载、页面跨标签复用 ID 的阶段 3 回归测试继续有效，替换其中旧协议调用。
- [ ] 保留普通研究正文、引用和浏览器页面状态输出的产品功能。若需要抽取已授权页面内容，采用官方可用的页面读取能力以及既有 Readability 等通用正文处理；研究来源限制及证据由宿主校验。
- [ ] 覆盖截图、内联图像、文件资源、只读调用、未知写入和多目标视觉验收的实际 MCP 回归测试。通过 `npm run backend:test` 与实际跨层测试。

**验收**：截图正常进入模型与比较流程，可信完成证据无伪造，普通任务无需视觉流程，多个参考图和多个标签页的视觉证据隔离。验证过程不得依赖具体业务 SDK。

**提交建议** `fix(agent): 统一 MCP 资源与可信执行证据`

## 7. 阶段 4 — 正式切换与冗余代码退役（P0）

**文件**：按第 2 节清单处理；涉及旧工具名称的全文检索范围为 `src`、`packages/ai`、`tests`、`scripts`、`docs`。

- [ ] 默认运行唯一经过验证的官方 MCP 执行后端，使用固定版本和真实运行配置。迁移期间只能在任务开始前选择后端；环境验证完成后移除旧后端开关。
- [ ] 删除 `playwright-tools.ts`、SDK 后端的 `playwright-provider.ts` 和其他无人调用的旧自动化代码。删除自制元素 ref、DOM 转换、Playwright locator 包装及重复工具 Schema。对于仍承担产品导航、Web 获取和文件授权的函数先移动到相应既有模块，并验证真实调用方。
- [ ] 清理 `host-browser.ts` 中以旧浏览器工具名称同时实现的分派逻辑；保持由来源和 Host 策略驱动的授权、隔离、资源证据和用户控制。将仅展示历史记录的名称映射保持为只读兼容。
- [ ] 审计 `playwright-core` 直接依赖。如果正式实现已经没有直接 SDK 消费者，删除直依赖，由官方 MCP 管理其内部依赖；用于集成测试的直接依赖按实际测试需求保留在 devDependencies。
- [ ] 运行 `rg` 核实旧模块引用清零，剩余的 `browser_*` 名称引用必须对应官方固定版本工具、历史展示或测试。验证模型请求不会同时出现重复动作工具。
- [ ] 将旧测试全部改为新入口，保留原有断言意图，包括同页表单变更、敏感字段、隐藏后台页、共享标签页、跨域 frame、脚本错误、等待和录入等。不得以删除失败测试完成迁移。
- [ ] 重点修复已观察到失败的 `tests/backend.test.mjs`、`tests/phase4b-tabs-and-extract.test.mjs`、`scripts/browser-eval-smoke.cjs`、`scripts/screenshot-smoke.cjs`、`scripts/research-smoke.cjs`；恢复完整图像 smoke 并确认桌面焦点失败是否可复现。对内置外部连接器的变化，同步其通用资源契约断言，领域行为保持在连接器内。
- [ ] 更新 `docs/architecture-principles.md` 及实际受影响的浏览器工具、权限和运行手册，记录官方工具目录来源及生产宿主选型。

**验收**：构建、全量测试通过，生产入口只使用官方 MCP，旧模块无调用者，发布配置不包含临时调试入口或 SDK 回退实现。

**提交建议** `refactor(browser): 退役自研浏览器自动化工具体系`

## 8. 阶段 5 — 完整产品回归及发布验收（P0）

### 通用场景矩阵

| 场景 | 验收标准 |
|---|---|
| 静态、SPA、动态表单及 Shadow DOM | 官方定位和等待能力正常；动作结果真实 |
| 多标签、同 URL、不同 profile、弹窗 | 目标身份准确；用户及任务隔离 |
| 页面 JS、iframe 与页面 SDK | 官方执行接口返回真实值；跨域及文件权限有效 |
| 资料查询、后台研究与并行任务 | 来源范围、预算、证据及只读策略有效 |
| 受控执行子任务 | 分配写入能力后能完成操作，其他任务无法越权 |
| 本地文件、附件、下载、截图 | 授权准确、路径受控、模型可获得图片及资源 |
| 截图与视觉验收 | 可见区、局部、全页、高 DPR 真实图像有效 |
| 普通文字任务 | 没有无关浏览器工具或强制视觉验收流程 |
| 停止/超时/关闭/断线/人工接管 | 结果状态真实、作用域隔离、无越权迟到写入或自动重放 |
| 安装、离线启动及升级 | 官方 MCP 与浏览器依赖可加载，历史数据可恢复 |

- [ ] 在锁定版本和实际 BrowserHost 上执行矩阵中的端到端用例，使用专门测试 profile、受控测试 URL 和非生产文件。
- [ ] 固定同一模型与相同任务，比较旧 SDK 适配方案和官方 MCP 方案的模型可见浏览器工具数、工具调用次数、完成率、耗时、token、权限提示次数及失败恢复结果。记录各项实际值；模型可见同类能力不得重复出现。默认能力与按需能力由真实任务结果决定，不人为压缩官方目录。
- [ ] 任选外部网页应用或外部技能进行黑盒验证，包括普通 JS SDK 调用、单区域操作、多区域任务、截图对比及任务交付。DataView 可以作为其中一个用例，与其他网页应用使用相同的工具和权限机制。外部仓库无需因 DV-AGENT 本次升级而修改；若发现外部应用独立缺陷，记录到该应用的单独任务中。
- [ ] 执行 `npm run build`、`npm run backend:test`、`node --test tests/*.test.mjs`、`npm run test:critical`、`npm run test:screenshot`、`npm run test:images`、`npm run test:credentials`。
- [ ] 执行 `npm run pack`，启动打包应用验证官方 MCP 真正从安装包资源加载，在离线环境完成普通本地测试网页操作。测试开关及实验端口不得成为生产默认配置。
- [ ] 对比既有基线。此前实际通过构建、Python 289 项、SDK 集成测试 3 项、Host 等专项 51 项，但全量 Node 测试与多个 smoke 失败。本次验收以修复后的完整回归实际结果为准。
- [ ] 保存验收报告、固定官方版本与已验证的生产连接方式。使用独立提交保留变更历史与可回滚能力，正式版本只发布通过真实验证的单一执行后端。

**验收**：全部通用矩阵的关键路径和全量自动化测试通过，实际安装包完成离线运行验证，外部应用场景的结果单独记录。

**提交建议** `test(browser): 完成官方 MCP 生产运行与全链路回归验收`

## 9. 执行顺序与发布门禁

| 顺序 | 阶段交付 | 强制验收 |
|---|---|---|
| 0 | 官方 MCP 与宿主选型 | 真实协议及资源隔离验证 |
| 1 | 官方 MCP 托管 | 权限、取消、并发与用户接管 |
| 2 | 官方工具注册 | 单一工具目录与通用子任务路由 |
| 3 | 证据与媒体链路 | 原始截图、视觉比较、可信效果 |
| 4 | 删除自研实现 | 生产唯一后端、旧入口清零 |
| 5 | 发布验证 | 全量回归、真实打包及外部黑盒场景 |

阶段 0 的宿主决策是本计划的关键前置依赖。若内嵌宿主无法满足官方 MCP 的控制边界，先完成宿主选型和相关产品 UI 生命周期改造，再推进后续阶段。禁止用业务特例、增加系统提示词或复制官方工具实现来规避问题。

## 10. 官方参考资料

- [Microsoft Playwright MCP 项目及工具说明](https://github.com/microsoft/playwright-mcp)
- [Playwright MCP 官方连接方式](https://github.com/microsoft/playwright.dev/blob/main/mcp/configuration/browser-extension.mdx)
- [Playwright MCP 配置与安全边界说明](https://github.com/microsoft/playwright.dev/blob/main/mcp/configuration/options.mdx)
- [Playwright MCP 发布记录](https://github.com/microsoft/playwright-mcp/releases)
- [Playwright MCP 文档](https://github.com/microsoft/playwright/blob/main/docs/src/getting-started-mcp.md)
