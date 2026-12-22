# DV-AGENT Playwright 接入与浏览器工具迁移实施计划

**目标**：采用成熟 Playwright 浏览器自动化能力，降低自研浏览器工具的维护成本，同时保留 DV-AGENT 内嵌浏览器产品体验、通用智能体能力及既有用户权限模型。

**架构**：先通过独立 Playwright MCP 验证工具能力，再验证现有 Electron `WebContentsView` 标签页的接管能力。生产方案优先复用官方 MCP 工具契约，若其会话粒度无法匹配现有授权模型，则由桌面 Host 使用 `playwright-core` 公共 API 实现薄适配层。每个任务仅选择一个浏览器执行后端。

**技术栈**：Electron 45.5.0、TypeScript、Python、现有 MCP SDK、固定版本的 Playwright MCP 或 `playwright-core`。

**执行方式**：按下列阶段实施，每阶段独立验证。本文是实施计划，尚未修改运行代码。

## 一、现状与目标边界

当前标签页由 `src/desktop/tabs.ts` 中的 `WebContentsView` 管理，身份通过 Electron session partition 隔离。`host-browser.ts` 已负责标签页控制权、子任务隔离、锁与网页授权，`browser-tools.ts` 实现浏览器工具分派，并依赖自写的读取、输入、截图及 CDP 脚本执行模块。Python 侧还包含浏览器状态、工具结果、视觉验收和任务完成判定。

迁移后的职责如下。

| 层级 | 职责 |
| --- | --- |
| Electron | 标签页 UI、用户会话、浏览历史、身份、登录、用户接管 |
| Desktop Host | 工具授权、目标解析、单标签页锁、文件和任务生命周期、调用结果归一化 |
| Playwright | 定位、等待、DOM 操作、页面脚本、截图、鼠标键盘、上传 |
| Agent Python | 模型、计划、子任务、通用工具登记与效果、资源及交付状态 |
| Skill-DataView / SDK | 组件选型、页面布局、真实 SDK 调用与领域验收 |

```mermaid
flowchart TD
    A[Agent Python] --> B[Desktop Host / 授权与目标绑定]
    A --> M[通用 MCP / 技能 / 工作区]
    B --> C[Playwright 浏览器后端]
    C --> D[已授权 Electron 网页标签页]
    D --> E[网页应用 / DataView SDK]
```

### 全局约束

- 保持模型只看到一套浏览器操作工具，迁移期间旧后端仅作按任务选择的临时回退。调用开始后禁止自动跨后端重试。
- 保留标签页、身份、用户授权、研究来源限制、取消机制和已开始操作的不确定性。
- Playwright 会话必须绑定到宿主权威 `runId/profileId/tabId`。禁止根据 URL 或 Playwright 页序号推测用户标签页。
- 不向模型分发浏览器级 CDP 地址、Host 权限凭据或任意 Node.js 执行能力。官方 MCP 的不受限代码执行工具不纳入默认能力集。
- 通用内核禁止新增 DataView、Figma 等平台专用执行逻辑。Skill-DataView 保持通用宿主能力描述。
- 安装依赖锁定经过验证的版本，安装包可离线启动其自带运行能力，不在正常工具调用时临时下载依赖。

## 二、阶段 0：技术验证与选型（P0）

**文件范围**

- 新增 `tests/playwright-integration.test.mjs`，承载实际 Electron/Playwright 集成验证（必要时使用独立 Electron 入口）。
- `package.json`、锁文件，仅在确定验证版本后加入依赖。
- `src/desktop/tabs.ts`、`src/desktop/main.ts`，仅建立验证用的连接入口。

**步骤**

- [ ] 使用官方 `@playwright/mcp` 固定版本，在独立测试浏览器中验证 `tools/list` 和 `tools/call`。约定测试页面包含普通表单、延迟出现元素、跨 iframe 元素、滚动区域和 canvas。
- [ ] 运行独立浏览器中的 DataView SDK 只读调用、可撤销测试写入、截图和文件上传；使用非生产测试页面。
- [ ] 在测试模式启动 DV-AGENT Electron，验证 `chromium.connectOverCDP(endpoint)` 对实际 `WebContentsView` 页面的读取、点击、evaluate、iframe、截图与上传。
- [ ] 验证 Electron 侧权威网页 ID 与 CDP target ID 能否可靠绑定。可在实验中比较网页 CDP 会话的 target 信息与 Electron `webContents` 的 target 信息，禁止依赖私有 Playwright 对象字段或 URL 匹配。实验须覆盖两个 URL 相同的标签页、两个 partition、前后台切换、弹窗以及网页关闭重建。
- [ ] 验证 MCP 的标签页选择、会话保存、连接关闭及权限边界。确认工具调用是否能稳定限定到独立授权上下文，并覆盖工具返回前后的导航与撤权竞争。
- [ ] 验证连接断开不会关闭用户浏览器或持久登录会话。保存真实测试结果、依赖版本、连接可用性和权限限制。

**选型决策**

| 验证结果 | 生产实现 |
| --- | --- |
| 官方 MCP 可以可靠绑定目标且满足授权隔离 | 使用官方 MCP，通过 Host 托管其连接、工具注册和权限 |
| MCP 的上下文粒度不足，但公共 Playwright SDK 可以稳定控制授权目标 | Host 内采用 `playwright-core` 薄适配，由 Host 显式选择 Page/Frame |
| Electron CDP 接管无法满足隔离、稳定性或实际部署边界 | 保留独立 Playwright 浏览器作为可选执行面，内嵌浏览器暂不切换。提交验证结论后决定是否调整浏览器宿主架构 |

验证阶段只在测试模式建立 CDP 连接。正式发行需证明连接边界不会将主窗口、其他身份页面或未授权标签页暴露给智能体或其他不受信任的工具，不能将临时调试端口直接当作生产接口。

**验收**：同时通过页面操作、双身份隔离、同 URL 双标签、登录会话保留与 SDK 测试写入，才进入内嵌浏览器迁移。官方 MCP 启动成功不代表 Electron 集成通过。

## 三、阶段 1：Host 托管浏览器后端（P0）

**预计文件**

- 新增 `src/desktop/playwright-provider.ts`，负责选定的唯一生产接入实现及会话生命周期。
- 修改 `src/desktop/host-browser.ts`、`host.ts`、`tabs.ts`、`package.json`、锁文件。
- 测试 `tests/host.test.mjs`、`tests/playwright-integration.test.mjs`。

适配模块消费现有 Host 上下文和授权检查。接口按以下语义实现，复用现有类型与内部方法，避免重复的会话系统。

```ts
interface BrowserTarget {
  runId: string;
  profileId: string;
  tabId: string;
  pageRevision: number;
}

interface BrowserExecutionProvider {
  listTools(): Promise<unknown[]>;
  call(target: BrowserTarget, name: string,
       args: Record<string, unknown>, signal: AbortSignal): Promise<unknown>;
  release(runId: string): Promise<void>;
}
```

- [ ] 使用 Host 权威目标解析，建立 Page/Frame 或 MCP 会话绑定。目标关闭、导航或撤权时清理失效引用。
- [ ] 复用 `withTabLock`、`authorize`、`isTabAllowed`、研究范围及共享标签页检查。授权完成后在锁内复核目标身份与导航版本。
- [ ] 按 run 固定后端。发生 Playwright 断线、超时、页面关闭或取消时明确区分未开始、已完成、失败和执行结果未知。对已开始操作禁止盲目重试。
- [ ] 连接释放时保留用户标签页；临时任务资源由原有生命周期管理清理。
- [ ] 测试授权撤销竞争、用户接管期间调用、两个 chat 并发执行和子任务取消；确保 Playwright 中的后台标签页变化不会切换用户前台。

**验收**：未授权目标的调用在执行前被拒绝。并发不会串页，任务释放不会关闭用户标签页；后端异常不会导致重复提交。

## 四、阶段 2：迁移基础工具与真实 SDK 调用（P0）

**预计文件**

- `src/desktop/browser-tools.ts`、`browser-read.ts`、`browser-input.ts`、`browser-navigation.ts`、`browser-screenshot.ts`、`browser-eval.ts`、`browser-eval-context.ts`、`browser-cdp*.ts`。
- `src/desktop/host-browser.ts` 及已有浏览器测试文件。
- `packages/ai/dv_agent/browser_tools.py`、`tool_registry.py`、`tool_policy.py`、`mcp_client.py`（按实际接入路径修改）。

| 既有能力 | 官方 MCP / SDK 对应能力 | 保留的产品边界 |
| --- | --- | --- |
| browser_read | Snapshot / Locator.ariaSnapshot | 网页正文提取、研究证据仍作为独立读取能力 |
| browser_click/input/press | Click / Fill / Press 或 Locator 对应方法 | 标签页授权与取消 |
| browser_hover/drag | Hover / Drag、Locator 或坐标操作 | 目标确认与动作风险 |
| browser_navigate | Navigate / Page.goto | Electron 标签页与历史管理、导航授权 |
| browser_eval | Evaluate / Page.evaluate、Frame.evaluate | 仅在授权网页执行，保留文件绑定与执行阶段判断 |
| browser_screenshot | Take screenshot / Page.screenshot、Locator.screenshot | 附件注册、图像元数据与图片生命周期 |
| browser_upload_file | File upload / Locator.setInputFiles | 本地路径与附件授权 |
| 浏览器 tab 工具 | Host Tabs + Playwright Page 映射 | 所有用户标签页控制权 |

- [ ] 依据固定版本 MCP 的真实 `tools/list` 或公共 SDK 文档实施映射。旧工具名如需短期兼容，仅通过同一后端调用，不提供两份模型工具定义。
- [ ] 优先替换只读快照、元素和全页截图；接着迁移定位、点击、输入、导航与等待。测试 DOM 动态重建、iframe、canvas、弹窗、滚动与 DPR。
- [ ] 迁移 `browser_eval`。利用 `Page.evaluate`/`Frame.evaluate` 执行页面 JS，继续支持 `window.__DVSDK__`、Promise、JSON 返回值及受权文件参数。DataView SDK 是测试应用，不在 adapter 中识别业务方法名。
- [ ] 保留原有附件解析及受权上传；使用 Playwright 文件输入能力或页面脚本传入已授权的文件数据。验证附件图片上传、大小限制与取消操作。
- [ ] 接入官方原生工具返回，避免重新拼装完整 DOM 读取系统。研究正文抽取和可信 HTTP 证据继续复用现有逻辑，浏览器控制后端通过统一读取能力提供页面信息。
- [ ] 执行 `npm run build`、`node --test tests/browser-tools-phase1.test.mjs tests/browser-tools-phase2b.test.mjs tests/browser-screenshot.test.mjs tests/browser-eval.test.mjs tests/host.test.mjs tests/playwright-integration.test.mjs`。

**验收**：普通网页交互、页面 JS、截图、文件上传及真实 SDK 测试用例均通过；单个任务仅使用选定的 Playwright 后端。

## 五、阶段 3：精简通用运行状态与视觉闭环（P1）

Playwright 能替换底层页面操作。业务效果、图片资源引用及交付是否完成仍需可靠的通用契约。本阶段修复上一轮 Review 的缺口，并删除与旧浏览器实现重复的状态维护逻辑。

**预计文件**

- `packages/ai/dv_agent/tool_executor.py`、`browser_state.py`、`tool_registry.py`、`media.py`、`state_machine.py`、`visual_compare.py`、`uncertain_action_tools.py`、`plan_control_tools.py`。
- `packages/ai/tests/test_kernel_generalization.py`、`test_media_pipeline.py`、`test_visual_loop_and_budget.py` 等现有测试。

- [ ] 权威调用结果包含宿主确认的目标身份、执行阶段、页面状态及可用证据。复用规范化 ToolEffect。对任意页面 JS 或 MCP 的执行成功保持效果可核验语义，正则只辅助风险评估；未执行的写入分支和只读查询不能伪造 `applied`。
- [ ] 图片截图和附件使用独立资源身份。相同内容和元数据重复加载保持版本，实际资源变化触发证据失效；截图刷新仅更新观察资源，已绑定参考截图应保留。
- [ ] 视觉目标 ID 纳入 tab、kind、selector/zone 等稳定范围。已有目标绑定优先选择对应参考图，多个未绑定候选图需要消歧；跨标签复用 ID 应拒绝。
- [ ] 完成门禁核验全部必需目标及当前有效证据。任务要求实质修改时重新核验，禁止沿用旧资源的完成证据；普通问答、资料检索或网页操作仅在明确有视觉要求时激活视觉验收。
- [ ] 阶段回归用例固定以下缺陷：未执行写入被识别为 applied、外部 MCP 仅报告成功、只读查询清空验收、双元素目标冲突、同 ID 跨 tab、必需目标缺失、要求从文件 A 改为 B、同图重复加载产生假版本变化。
- [ ] 执行 `npm run backend:test`，验证通用完成门禁、只读研究和长任务回归。

**验收**：上述直接复现的缺陷全部有测试覆盖并通过。视觉验收按任务需要启用，通用内核中不添加 Playwright 方法以外的业务命名特判。

## 六、阶段 4：真实业务与通用场景验收（P1）

| 场景 | 验收要求 |
| --- | --- |
| 普通表单、网页导航、iframe | 定位、操作、等待和取消正常 |
| 同 URL 多标签、多 profile | 目标和身份隔离，用户授权生效 |
| 浏览器人工接管 | 暂停执行，恢复后读取最新状态 |
| 只读研究与多个子任务 | 各自后台范围，禁止越权写入，证据有效 |
| DataView 单组件还原 | SDK 创建、配置、读回核实、局部截图 |
| DataView 整页还原 | 使用同一参考图和相同模型进行对照；记录选型、各区落地、整页截图和视觉证据 |
| 图片、设计平台链接、网页参考、文字需求 | 同一执行机制，来源技能各自解析；文字任务可跳过视觉步骤 |
| 上传、下载、保存预览 | 文件授权，真实资源和已知结果状态 |
| 禁止保存、运行页面不可访问 | 真实报告缺口，避免把占位渲染当作最终验收 |
| 断线、超时、关闭标签页 | 不跨后端自动重复执行，保留可恢复状态 |
| 安装包与离线启动 | 固定依赖可加载，测试模式 CDP 配置不进入发行默认设置 |

比较旧、新后端时使用同一模型、技能版本、参考资源、初始页面及近似任务预算。记录完成状态、工具成功率、工具调用次数、总耗时、Token 使用、组件选型及人工视觉评价。Playwright 的交互稳定性和模型的还原质量分别记录。

DataView 源目录 `D:/project11/dsf-product-dataview/packages/@dsf/cli-dataview/skill-dataview` 保持宿主通用性。如测试发现技能文档描述依赖旧工具，可在源目录修正为能力描述；SDK 沿用 `designer` 原有公共契约，只有确认真实 SDK 缺陷时才单独修改。

- [ ] `npm run build`
- [ ] `npm run backend:test`
- [ ] `node --test tests/*.test.mjs`（构建完成后运行）
- [ ] `npm run test:critical`
- [ ] `npm run test:screenshot`、`npm run test:images`、`npm run test:credentials`
- [ ] 在 DataView 仓库根目录执行 `node tests/dataview-sdk.cjs`
- [ ] `npm run pack` 并使用打包应用验证实际运行

**验收**：新后端覆盖全部关键场景且权限和任务状态验证通过。历史基线为后端 284、Host/Figma 34、DataView SDK 278 项测试通过；迁移后以实际测试输出为准。

## 七、阶段 5：正式切换及代码清理（P2）

- [ ] 默认选择已验证的 Playwright 后端。迁移期间仅在任务启动前允许切换旧后端；已执行任务继续使用原后端或停止后人工确认结果。
- [ ] 依据 `rg` 全仓库调用引用逐项清理旧浏览器读取、输入、截图、CDP 会话及脚本执行实现。`browser-read.ts`、`browser-navigation.ts` 等文件可能仍承担正文、授权或产品导航职责，先迁移有用职责再删除失去调用方的函数或文件。
- [ ] 删除重复工具 Schema、旧快照元素编号、过期工具提示和只为旧浏览器工具存在的兼容分支。保留历史记录展示所需的最小兼容映射。
- [ ] 保留 `tabs.ts`、`host-browser.ts` 中承担标签页 UI、生命周期、安全授权、研究隔离的产品机制；统一后端接口，不长期维护两套浏览器执行路径。
- [ ] 重跑阶段 4 的回归与打包测试，记录实际结果，确认无遗漏后移除临时回退入口。

## 八、实施顺序与交付检查

| 顺序 | 独立交付 | 建议提交信息 |
| --- | --- | --- |
| 0 | Electron 与 Playwright 实验、选型结论 | `test(browser): 验证 Playwright 接管与标签页隔离` |
| 1 | Host 托管执行后端和授权 | `feat(browser): 接入 Playwright 浏览器执行后端` |
| 2 | 基础能力迁移与 SDK 调用 | `refactor(browser): 迁移浏览器操作至 Playwright` |
| 3 | 通用效果、资源、视觉和任务契约 | `fix(agent): 完善执行效果与验收状态一致性` |
| 4 | 实际场景回归和发行验证 | `test(browser): 验证浏览器迁移和跨场景执行` |
| 5 | 默认切换、删除已替代逻辑 | `refactor(browser): 清理已替代的自研自动化实现` |

各阶段单独提交，保持可回退。先完成技术验证与生产选型，避免提前重写整个 Python 内核或修改 DataView SDK。阶段 0 若发现内嵌 Electron 不具备可接受的接入条件，以验证结论调整方案。

## 官方参考资料

- [Playwright MCP 官方项目与工具配置](https://github.com/microsoft/playwright-mcp)
- [Playwright 连接已有 Chromium 浏览器](https://playwright.dev/docs/api/class-browsertype#browser-type-connect-over-cdp)
- [Playwright Electron 支持](https://playwright.dev/docs/api/class-electron)
- [Playwright Locator 与自动等待](https://playwright.dev/docs/locators)
- [Playwright 页面 API](https://playwright.dev/docs/api/class-page)
- [Electron 调试端口配置](https://www.electronjs.org/docs/latest/api/command-line-switches)
