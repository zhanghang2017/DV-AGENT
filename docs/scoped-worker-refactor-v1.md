# DV-AGENT ScopedWorker 统一重构方案 V1

## 一、重构目标与架构边界

将现有 Explore、Distill、Parallel Tasks 收敛到统一的 ScopedWorker 执行机制，增强子任务独立执行、上下文隔离、持续分析和任务收敛能力，同时降低主 Agent 的上下文负担及重复推理成本。

采用 **一个主 Agent、一种 ScopedWorker、一套共享执行内核、双层收敛机制**。

本次重构以 OpenAI Codex 的独立子线程、Claude Code 的子代理权限及上下文恢复、Anthropic 的按任务复杂度分配执行资源为设计参考。

### 1.1 首版交付范围

| 能力 | V1 决策 |
|---|---|
| ScopedWorker 统一执行 | 实施 |
| Explore 下沉 | 实施 |
| Distill 下沉 | 实施 |
| Parallel Tasks 统一 | 实施 |
| 独立上下文与工具集合 | 实施 |
| 主任务与 Worker 双层收敛 | 实施 |
| 父子共享执行预算 | 实施 |
| Run 内 Suspend / Resume | 实施 |
| 统一结构化回执 | 实施 |
| 两段式外存 | 实施 |
| KV Cache 稳定性 | 实施 |
| Worker 推理强度配置 | 实施 |
| Worker 写入 | 下一阶段 |
| 跨 Run 持久化 | 暂缓 |
| ArtifactRegistry | 不引入 |
| Patch Pipeline | 不引入 |
| 分布式锁、租约 | 不引入 |

保留 `explore` 和 `parallel_tasks` 两个现有模型工具入口，内部统一执行。V1 不新增第三个派发工具。

### 1.2 架构硬约束

- 禁止大屏、Figma 等业务语义进入 Runtime 核心。
- 禁止通过堆叠系统提示词解决确定性问题。
- 禁止 Worker 递归创建 Worker。
- 禁止 Worker 扩大父任务权限。
- 禁止通过创建和恢复 Worker 重置任务预算。
- 禁止默认对所有大型结果调用模型提炼。
- 禁止新增独立的调度模型、监督模型和裁判模型。
- 优先复用现有 ExecutionLedger、RunContext、AgentExecutor、ToolDescriptor、InfoGain 和 Convergence。

---

## 二、目标架构

```mermaid
flowchart TB
    User([User Input]) --> Policy[ModePolicy<br/>ask / plan / craft]

    Policy --> Main[Main Agent<br/>目标理解 / 决策 / 交付]

    subgraph SharedRuntime[Shared Runtime]
        Ledger[ExecutionLedger<br/>共享总预算]
        Context[Context Assembly<br/>稳定前缀与动态尾部]
        Guard[Tool Contract<br/>权限与资源校验]
        Storage[Result Offload<br/>外存及引用]
        Gain[InfoGain + Convergence<br/>统一进展与收敛判断]
    end

    Main --> Decision{执行方式}

    Decision -->|轻量任务| Direct[Direct Tool Execution]
    Decision -->|独立子目标| Dispatch[Existing Tool Entrypoints]

    Dispatch --> Explore[explore]
    Dispatch --> Parallel[parallel_tasks]

    Explore --> Spec[Normalize WorkerSpec]
    Parallel --> Spec
    Distill[On-demand Distill] --> Spec

    Spec --> Check{已有可复用 Worker}

    Check -->|无| Create[Create Worker]
    Check -->|有| Changed{是否存在有效变化}

    Changed -->|无| Cache[复用有效回执]
    Changed -->|有| Resume[Resume Worker]

    Create --> Worker
    Resume --> Worker

    subgraph WorkerRuntime[ScopedWorker]
        Worker[Independent RunContext]
        Worker --> Executor[Shared AgentExecutor]
        Executor --> Tools[Scoped Read-only Tools]
        Tools --> Result{结果是否超预算}

        Result -->|否| WC[Worker Convergence]
        Result -->|是| Offload[外存并保留紧凑结论]

        Offload --> WC

        WC -->|继续| Executor
        WC -->|完成或阻塞| Receipt[WorkerReceipt]
        WC -->|达到限制| PartialReceipt[Partial Receipt]
    end

    Receipt --> Lifecycle{生命周期}

    Lifecycle -->|临时| Release[Release]
    Lifecycle -->|可复用| Suspend[Suspend]

    Release --> Merge[Runtime 汇总回执]
    Suspend --> Merge
    PartialReceipt --> Merge
    Cache --> Merge
    Direct --> Merge

    Merge --> MC{Main Convergence}

    MC -->|目标完成| Final([Final Answer])
    MC -->|有效进展| Main
    MC -->|连续无进展| Review[重新决策]

    Review --> Gap{存在明确证据缺口}

    Gap -->|是| Limited[有限补充探索]
    Gap -->|否| Partial([阶段性结果 可继续])

    Limited --> Main

    Main -.-> Ledger
    Worker -.-> Ledger
    Main -.-> Context
    Worker -.-> Context
    Tools -.-> Guard
    Offload -.-> Storage
    WC -.-> Gain
    MC -.-> Gain
```

主 Agent 保留直接执行能力，简单任务不经过额外的 Worker 调度。

Worker 负责具有独立目标、独立上下文或大量资料分析需求的子任务。

所有状态判断、预算校验、上下文组装、权限校验和结果交接由 Runtime 确定性代码维护。

---

## 三、统一 ScopedWorker 执行模型

### 3.1 重构现有执行链路

当前 `run_parallel_tasks()` 已具备独立 RunContext、工具注册、模型调用、取消以及并发管理基础。

沿用该执行链路，将其中单个 Worker 的创建、执行和结果处理提取为统一的 `ScopedWorker`。

职责划分：

| 模块 | 重构后职责 |
|---|---|
| `parallel.py` | 请求校验、并发调度、结果汇总、兼容入口 |
| `scoped_worker.py` | Worker 配置、实例、执行、恢复、回执 |
| `explore.py` | 探索任务适配、读取资格和来源保护 |
| `distill_agent.py` | 已完成下沉并移除无调用方的旧 Distill 专属执行逻辑 |
| `reference_router.py` | 统一 Skill 整文件容量判断、Reference 路由、版本校验与有效结果复用 |
| `execution.py` | 父子预算与执行消耗 |
| `info_gain.py` | 主任务和子任务的进展识别 |
| `convergence.py` | 分层收敛参数与停止判断 |
| `react_loop.py` | 接通 Worker 收敛执行路径 |

原则上只新增一个 `scoped_worker.py` 核心模块，不新增独立 WorkerManager、BudgetManager、ReceiptManager。

### 3.2 WorkerSpec

采用内部配置描述任务能力。

```python
@dataclass(frozen=True)
class WorkerSpec:
    objective: str
    context_refs: tuple[str, ...]
    allowed_tools: tuple[str, ...]

    lifecycle: Literal[
        "ephemeral",
        "run_scoped",
    ] = "ephemeral"

    reasoning_effort: str = "inherit"
    result_schema: dict | None = None
    scope_id: str | None = None
```

V1 所有 Worker 强制只读，不提前开放尚未实现的写权限配置。

以下信息由 Runtime 从父任务继承：

- 产品模式。
- Profile、Workspace、Chat 身份。
- 最新有效用户约束。
- 工具权限上限。
- 剩余执行预算。
- 已授权的资源和技能。
- 取消信号。

Model 不得自行指定可信身份、授权范围及预算上限。

不引入 `WorkerType.EXPLORE`、`WorkerType.DISTILL` 等固定类型枚举。

### 3.3 Worker 实例

ScopedWorker 持有：

```python
worker_id
spec
context
status
last_receipt
```

复用 RunContext 已有的：

- messages
- execution ledger
- tool registry
- execution facts
- information gain state
- task state
- cancellation

避免维护第二套重复状态。

### 3.4 现有能力迁移

| 原能力 | 新执行配置 |
|---|---|
| Explore | 临时只读 Worker，限制参考资料和读取工具 |
| Distill | 临时只读 Worker，只允许读取指定外存引用 |
| Parallel Tasks | 多个独立 ScopedWorker 并行调度 |
| 深度分析 | 可复用只读 Worker，允许更高推理强度 |
| 验证分析 | 限定证据范围的只读 Worker |

保留现有两种工具 Schema、返回兼容字段及调用方式。

`parallel_tasks` 允许增加可选的 `resumeWorkerId`、`reasoningEffort` 和 `contextRefs` 参数。默认行为兼容旧调用。

`explore` 维持既有调用协议，默认使用临时 Worker。

---

## 四、模式、权限与业务隔离

### 4.1 复用 ModePolicy

现有 `state_machine.py` 已有产品模式策略，而 `tool_registry.py` 中的 `ExecutionPolicy` 用于工具执行属性。

不创建第三套重复的产品模式策略。

| 执行模式 | 主 Agent | V1 Worker |
|---|---|---|
| ask | 只读问答 | 只读分析 |
| plan | 规划、确认及现有批准后执行流程 | 只读分析 |
| craft | 按授权执行 | 只读分析 |

Worker 继承父任务产品模式作为上下文信息，执行入口独立使用受限的只读任务流程，避免误触发主任务的规划、确认或自动执行节点。

### 4.2 统一 Worker ToolRegistry

将当前 `build_worker_registry()` 和 `guard_reads()` 的公共逻辑合并。

最终有效权限取以下范围的交集：

```text
父任务实际可用工具
∩ 当前执行阶段权限
∩ Worker 已授权工具
∩ 工具声明的只读能力
∩ 当前资源访问范围
```

必须保留：

- ToolDescriptor 完整元数据。
- MCP 只读资格和工具指纹校验。
- Deferred Tool 的受限发现能力。
- 已授权 Skill 范围。
- 每次读取时重新检查工具资格。
- 不可信输出标记。
- 已有来源记录与读取限制。

明确区分未指定工具范围和显式空工具集合。显式空集合代表无可用工具，不得回退为全部只读工具。

禁止 Worker 使用：

- `explore`
- `parallel_tasks`
- `ask_user`
- 写入工具
- 授权变更工具
- 未经授权的动态工具调用入口

### 4.3 资源访问隔离

Distill 即使只拥有 `tool_result_read`，也必须限制它能读取的具体 ref。

Worker 仅允许读取：

- 父任务明确传入的授权资源。
- 当前 Worker 自身产生的合法资源。
- 经宿主明确共享的资源。

不能仅通过将 Worker 的 `runId` 替换为父任务 `runId` 获得父任务全部资源访问能力。

复用现有宿主资源身份校验、版本信息和子任务隔离策略。

### 4.4 禁止业务渗透

核心模块只使用通用概念：

```text
objective
resource_ref
scope_id
version
capabilities
access
evidence
verification
```

业务对象识别、资源解析、操作语义、领域验证全部属于 ToolDescriptor、Skill 或 Adapter。

禁止在 ScopedWorker、Convergence、InfoGain、Budget、Context Assembly 中添加任何具体业务的名称、字段猜测、关键词判断和专属分支。

---

## 五、任务收敛与 Worker 收敛

这是本次重构的核心 P0。

### 5.1 接通现有收敛机制

当前 `react_loop.py` 的关键判断存在：

```python
if not self.workflow and not run.get("parentRunId"):
```

导致带有 `parentRunId` 的 Worker 跳过部分统一收敛逻辑。

重构时将以下公共能力接入 Worker：

- 收敛状态初始化。
- 每批 InfoGain 评估。
- 连续无进展判断。
- 重复调用判断。
- 有限重新决策。
- 预算收尾。

主任务独有的最终交付、用户澄清、计划确认和全局验收保留在主任务路径。

不直接删除所有 `parentRunId` 判断，需要逐项区分公共收敛和父任务专属行为。

### 5.2 双层收敛

```mermaid
flowchart LR
    subgraph Main[Main Agent]
        M1[用户目标]
        M2[实际目标进展]
        M3[交付与验收]
        M1 --> M2 --> M3
    end

    subgraph Worker[ScopedWorker]
        W1[子任务目标]
        W2[有效证据]
        W3[完成或部分回执]
        W1 --> W2 --> W3
    end

    M1 --> W1
    W3 --> M2
```

主任务评估用户目标是否推进。

Worker 评估当前子任务是否获得足够证据、解决明确问题或完成要求的输出。

### 5.3 收敛核心护栏

收敛统一依赖两类客观、通用的确定性护栏，不再按固定探索轮次阈值强制中断持续产生新事实的正常任务：

| 护栏 | 负责识别与约束 |
|---|---|
| `consecutiveNoGainRounds` | 重复读取、连续相同失败、状态震荡（2/3 轮提示，4 轮客观停滞收敛） |
| `ExecutionLedger` 预算 | 主任务全局请求/时间/轮次上限与 75%/90% 水位；Worker 局部请求上限 |

`explorationRounds` 仅保留作为可观测计数指标，不作为硬停闸刀。

### 5.4 主任务与 Worker 收敛边界

| 参数 | Main | 临时 Worker | Run 内复用 Worker |
|---|---:|---:|---:|
| 客观停滞收敛阈值（`consecutiveNoGainRounds`） | 4 批 | 4 批 | 4 批 |
| 局部模型请求上限 | 全局预算 | 4 次 | 8 次 |
| 允许重新委派 | 允许 | 禁止 | 禁止 |
| 直接请求用户澄清 | 允许 | 禁止 | 禁止 |

局部限制始终服从父任务剩余预算和用户已有配置。

### 5.5 有效进展认定

| 事件 | 主任务进展 |
|---|---|
| 创建或恢复 Worker | 否 |
| 获取新外存引用 | 否 |
| Worker 返回新资料 | 默认否 |
| 重写计划或笔记 | 否 |
| 新登记一个未解决问题 | 否 |
| 解决已登记问题并关联新的真实证据 | 是 |
| 完成用户要求的明确子目标并具备证据 | 是 |
| 用户完成必要澄清 | 是 |
| 已验证的执行或验收结果 | 是 |

Worker 回执中的来源必须能够追溯到真实执行记录。

由 Runtime 校验源调用、资源版本、授权范围及关联目标，不能仅凭 Worker 自报 `completed` 清空主任务探索状态。

Worker 的子调用证据通过受控回执导出并建立父级可引用记录，保持现有 evidence 校验有效，不允许伪造父任务工具调用 ID。

### 5.6 主任务停止策略

沿用此前确认的产品行为。

```text
连续探索未形成有效进展
    ↓
要求重新决策
    ↓
已有证据足够 → 执行或交付
存在明确缺口 → 有限补充探索
需要用户决定 → ask_user
仍无法说明缺口 → 返回阶段性结果
```

阶段性结果包含：

- 已完成内容。
- 已确认事实。
- 尚未解决的问题。
- 停止原因。
- 可以继续的下一步。

保留用户显式继续能力。

涉及未知副作用的任务，优先进入已有副作用确认和恢复流程。

### 5.7 Worker 停止策略

满足以下任一条件，Worker 即进入收尾：

- 子目标已经满足。
- 已获得足够的有效证据。
- 已授权资源耗尽。
- 连续探索未取得有效进展。
- 需要扩大授权。
- 需要父任务补充条件。
- 局部或全局预算不足。
- 父任务取消。

需要补充条件时返回 `partial` 和明确的阻塞原因，禁止 Worker 自行向用户提问。

---

## 六、统一预算与执行效率

### 6.1 父子共享预算

复用现有 ExecutionLedger，子 Ledger 引用根 Ledger。

```mermaid
flowchart TB
    Root[Root ExecutionLedger]

    Root --> Main[Main Ledger]
    Root --> A[Worker A Ledger]
    Root --> B[Worker B Ledger]
    Root --> C[Worker C Ledger]

    Main --> Shared[共享请求额度与有效截止时间]
    A --> Shared
    B --> Shared
    C --> Shared
```

统一规则：

- 根 Ledger 保存总消耗。
- Worker Ledger 保存局部消耗。
- 每次模型请求同时校验全局及局部额度。
- 在实际请求开始前原子完成检查与扣减。
- 普通模型、总结模型、重试和压缩请求不得绕过预算。
- 并发执行的活跃时间按根任务实际墙钟时间计算，避免重复累加。
- 排队结束后再次计算剩余时间。
- 等待用户授权不计入有效执行时间。
- 主任务预留最后 2 次模型请求用于必要收尾，剩余额度不足时禁止继续派发。

统一使用根 Ledger 的有效预算计算，删除并行入口独立的 `45` 次默认回退。

已有配置中 `0` 表示未设置用户硬限制，保持这一兼容语义，复用现有根任务 100 次安全保护及软收尾机制。V1 不擅自修改桌面端用户预算配置。

### 6.2 限制并发与委派

| 参数 | V1 默认值 |
|---|---:|
| 最大委派深度 | 1 |
| 默认模型型 Worker 并发 | 3 |
| 最大并发 | 保持现有 8 |
| 同时保留的可恢复 Worker | 3 |
| 临时 Worker 请求上限 | 4 |
| 可恢复 Worker 累计请求上限 | 8 |

保留现有委派批次保护。命中合法缓存不计入新派发次数，实际恢复并执行时计入。

多个轻量读取优先使用已有工具并发能力。

### 6.3 异步结果汇总

内部按完成顺序处理 Worker 结果，保持最终数组与原始任务顺序一致。

- 完成一个 Worker 时更新对应活动记录及回执。
- 不因单个 Worker 完成就唤醒主模型。
- 默认等待全部明确要求的子任务结束。
- 仅在已具备确定性的完成条件时提前结束不再必要的只读任务。
- 无法确定哪些任务可省略时继续等待，避免丢失必要证据。
- 父任务取消或预算耗尽时取消剩余任务并回收资源。

现有 `parallel_tasks` 默认仍保持全部任务返回的语义。

### 6.4 消除重复模型调用

删除默认自动执行的以下链路：

```text
大型工具返回
→ 自动 Distill
→ Distill 再读外存
→ 额外模型总结
→ 主模型再次总结
```

超时、取消、预算不足时优先使用执行过程中已收集的有效结论构建回执。

取消和全局预算耗尽后禁止继续调用总结模型。

已有超时总结能力仅在局部任务提前结束、全局仍有充足预算且没有可用结构化结论时保留，所有消耗纳入统一预算。

### 6.5 推理强度

取消所有 Worker 统一降低为 `low` 的逻辑。

| 执行任务 | 默认策略 |
|---|---|
| Explore | low，保留现有模型兼容配置 |
| 按需 Distill | low |
| 普通并行任务 | 继承父任务 |
| 深度分析 | 允许显式指定 medium / high |
| 确定性结构提取 | 不调用模型 |

不额外调用模型判断任务复杂度。

模型不支持指定推理强度时，复用现有模型兼容处理。

---

## 七、上下文隔离、KV Cache 与外存

### 7.1 三段式上下文

主 Agent 与 ScopedWorker 复用现有上下文组装机制。

```text
┌───────────────────────────────────┐
│ Stable Prefix                     │
│ System Instructions               │
│ Stable Tool Schemas               │
│ Stable Context References         │
├───────────────────────────────────┤
│ Append-only History               │
│ Objective                         │
│ Tool Calls                        │
│ Compact Results                   │
│ Verified Decisions                │
├───────────────────────────────────┤
│ Dynamic Tail                      │
│ Current State                     │
│ Open Questions                    │
│ Remaining Budget                  │
│ Environment Changes               │
└───────────────────────────────────┘
```

约束：

- 工具 Schema 保持稳定顺序。
- 动态预算、Worker 活动和资源状态仅放在动态尾部。
- Worker 中间运行事件默认只用于 UI 与 Trace。
- 主模型只接收必要的最终回执。
- 不将 Worker 原始长历史回灌主窗口。
- 权限或工具版本变化时允许重建前缀。
- 继续使用已有前缀指纹和缓存指标。

本地恢复 messages 提高前缀复用概率，不承诺 Provider KV 必然命中。

### 7.2 两段式外存

优先修复当前 `explore.py` 超过 4000 Token 后清空 findings 和 constraints 的问题。

```mermaid
flowchart TD
    Result[Tool or Worker Result] --> Limit{超出内联上限}

    Limit -->|否| Inline[直接返回]

    Limit -->|是| Save[完整原文外存]
    Save --> Extract[提取有效结论与来源]
    Extract --> Summary{存在有效结论}

    Summary -->|是| Compact[紧凑结论 + ref]
    Summary -->|否| Outline[结构骨架 + ref]

    Outline --> Need{需要语义分析}

    Need -->|否| Query[按需局部读取]
    Need -->|是| Distill[只读临时 Worker]
```

保留现有外存触发阈值，Worker 紧凑回执默认最多 1200 Token，不设置最小长度。

处理优先级：

1. 保留关键 findings 和 constraints。
2. 保留来源引用。
3. 保留 unresolved。
4. 裁剪次要示例和重复内容。
5. 完整内容通过 ref 恢复。

`hasSummary=true` 必须存在真实非空结论。

“已探索某资源”、文件名、结构占位符和 `read_full_result` 均不能认定为有效摘要。

缓存命中同时校验资源版本、权限和已覆盖范围。Partial 回执只能表示已经实际覆盖的部分。

外存失败时保留安全范围内的内联结论，标记存储失败，禁止返回不存在的 ref。

### 7.3 Distill 下沉

移除仅根据字符长度自动启动 Distill 的行为。

采用以下顺序：

1. 已有有效结论直接使用。
2. 结构化结果通过确定性代码提取。
3. 局部数据使用 `tool_result_read` 查询。
4. 需要独立语义分析时，通过现有 `parallel_tasks` 携带授权 `contextRefs` 创建受限 Worker。

Worker 内部遇到大型结果时自行外存和局部读取，禁止再次派发 Distill。

不增加 `distill` 模型工具和专用 Agent 类型。

### 7.4 Skill 完整文件加载、自动委派与外存策略区别

Skill 采用**完整文件**作为最小加载单元，与普通工具大结果采用差异化读取策略，所有决策统一复用 `reference_router.py` 的容量与预算判断，不为特定业务或 Skill 单独设定阈值：

| 资源类型 | 主任务上下文充足 | 主任务上下文不足 |
|---|---|---|
| `SKILL.md` | 完整加载并注册执行契约 | 保留执行契约，自动委派只读 ScopedWorker 完整分析 |
| Skill 参考文件 | 完整加载 | 自动委派 ScopedWorker 整文件读取 |
| 多个 Skill 文件 | 按完整文件加载 | 仅按完整文件分配，超出文件自动委派，禁止截断单文件 |
| 普通工具大结果 | 正常内联返回 | 外存并保留 `_build_offload_outline()` 结构元信息，支持分页/范围/`expr`/关键词查询 |
| 已有有效 Worker 上下文 | 直接复用 | 显式 `resumeWorkerId` 恢复 |

关键边界与约束：

- **禁止 Skill 切片与旁路截断**：移除 `skill_read` 的 `offset`/`limit`/`query` 切片能力（历史调用携带切片参数时返回明确兼容错误）；消除 `skill_read` 在通用工具序列化阶段的截断与外存；禁止通过 `tool_result_read` 绕过 Skill 完整性要求。
- **主任务与 Worker 的上下文容量边界**：主任务依据剩余上下文窗口、必要输出空间与参考资料预算统一判定能否完整加载（覆盖主任务启动预加载、`skill_read` 单/多文件、Explore 自动委派及 Parallel `skillRefs`）；Worker 在独立上下文中完整读取授权 Skill 文件，单文件超出 Worker 自身容量时明确返回容量不足（`SKILL_CAPACITY_EXCEEDED`）与 `unresolved`，不截断、不递归委派；Skill 读取失败不得静默跳过或伪装成功。
- **执行契约与分析回执的职责边界**：工具激活、能力契约注册与可信用户约束继续由 Runtime 负责，Worker 分析结论仅作执行依据，不能替代执行方必需的完整契约，也不能扩大授权与写入权限；严格区分“摘要已生成（`summaryGenerated`）”“文件已完整读取（`fullFileLoaded`）”“执行契约已加载（`executionContractsLoaded`）”三种状态，不得混用。
- **外存结构元信息与检查点序列化**：普通工具大结果继续复用 `_build_offload_outline()` 保留 `resultRef`、资源版本、数据类型与规模、JSON 结构及首项字段、Markdown 章节/表格结构和可用读取方式；`_ownResultRefs` 与 `_authorizedRefs` 采用 JSON 安全序列化格式保存检查点，确保检查点保存/恢复后仍可通过现有授权机制访问，且不自动授权历史 Trace。

---

## 八、Run 内生命周期与 Resume

### 8.1 生命周期

```mermaid
stateDiagram-v2
    [*] --> Created
    Created --> Running

    Running --> Completed: 一次性任务完成
    Running --> Suspended: 保留后续执行上下文
    Running --> Failed: 不可恢复失败
    Running --> Cancelled: 任务取消

    Suspended --> Running: 有效恢复
    Suspended --> Released: 父任务结束或回收

    Completed --> Released
    Failed --> Released
    Cancelled --> Released
```

临时 Worker 完成后释放上下文。

可复用 Worker 在当前 Run 内挂起，保留必要 messages、任务状态、累计消耗、证据及资源版本。

Worker 实例保存在父任务运行时对象中，禁止将完整 Worker 对象、模型凭据、工具 Handler 或运行期锁写入数据库和 checkpoint。

### 8.2 创建与恢复规则

默认创建临时 Worker。

存在明确独立子目标且需要后续继续分析时，通过 `parallel_tasks` 的可选复用配置创建 Run 内 Worker，返回 Runtime 生成的 `workerId`。

恢复仅支持显式 `resumeWorkerId`，不通过语义相似度自动匹配历史 Worker。

恢复前检查：

- 同一 Run、用户身份和 Workspace。
- Worker 仍存在并处于可恢复状态。
- 用户最新授权范围。
- 工具及模型是否仍可用。
- 关联资源版本。
- 剩余父子预算。

### 8.3 有效恢复条件

满足以下至少一个条件才允许重新执行：

- 子目标明确变化。
- 获得新的授权资料。
- 关联资源版本发生变化。
- 之前缺失的证据已经提供。
- 新增有效执行结果需要分析。
- 用户明确要求继续且仍有合法预算。

目标、资源版本和授权均未变化时，优先返回仍然有效的已有回执。

没有可靠版本号或快照的动态资源不得直接认定为未变化。按需重新读取，不允许假定旧状态仍然有效。

复用机制收敛为以下两类，不额外建立 Skill 专用缓存，并已移除重复且无版本校验的 `_exploreResultCache`：

1. **自动探索文件覆盖复用（`reference_router.py`）**：仅缓存经运行时 `guard_reads` 真实读取验证且版本已知匹配的文件；未知版本不得标记为已覆盖。
2. **Run 内 Worker 恢复复用（`ScopedWorker` + `run_scoped`）**：显式 `resumeWorkerId` 恢复前先完成缓存命中判断再扣减派发额度；Skill 文件（含目录内参考文件）或资源版本变化时自动失效并重新执行；连续重建时累计已消耗请求数，禁止恢复或重置局部预算。

### 8.4 状态同步与回收

- 存在可靠版本差异时，将变化摘要加入动态尾部。
- 只有 Hash 变化时，重新读取相关状态。
- 权限缩小时，丢弃不再允许使用的上下文，必要时重新创建受限 Worker。
- 禁止恢复时重置累计消耗、收敛计数和重复失败记录。
- 同一 Worker 禁止并发 Resume。
- 超过保留数量时回收最久未使用的挂起 Worker，保留仍合法的紧凑回执。
- 父任务结束统一清理。

跨 Run 的“继续”沿用原有任务恢复机制，不恢复旧 Worker 实例。

---

## 九、统一 WorkerReceipt

所有 Worker 内部返回同一种执行回执。

```json
{
  "workerId": "worker_001",
  "status": "partial",
  "summary": "已经确认的有效结论",
  "findings": [],
  "constraints": [],
  "sourceRefs": [],
  "unresolved": [],
  "resultRef": null,
  "stopReason": "exploration_converged",
  "resumable": true
}
```

状态统一为：

| 状态 | 语义 |
|---|---|
| completed | 子任务完成 |
| partial | 已获得部分结果，尚有缺口 |
| failed | 未得到有效结果或不可恢复失败 |
| cancelled | 已取消 |

原则：

- `partial` 必须区分有效发现和未解决事项。
- `completed` 不自动表示父任务完成。
- `sourceRefs` 必须由实际执行来源校验。
- 自定义 `resultSchema` 保留原有结构化结果和 Schema 校验。
- 超预算、超时和取消不得伪造成功。
- 原始长结果仅通过 resultRef 访问。

兼容适配层继续提供原有 `ok`、`result`、`structured`、`findings`、`gaps` 等返回字段，避免破坏现有调用方和 UI。

V1 不提前增加 mutations、owners、contributors、patches 等写协作字段。

---

## 十、实施顺序

### Phase 1 — 建立基线和回归保护

- 运行现有测试，记录重构前基线。
- 使用现有 Trace 构建通用回放样本。
- 补充空摘要、重复探索、预算超发、Worker 收敛失效和回执丢失测试。
- 优先保留现有用户代码与已完成的 P0 修改。

### Phase 2 — 修复结果交接和自动蒸馏

- 修复超限结果清空结论。
- 修复空摘要误标记。
- 修复 Partial 缓存覆盖错误。
- 移除按结果长度自动启动 Distill。
- 收敛超时额外模型总结。

### Phase 3 — 统一预算和双层收敛

- 接通 Worker 收敛路径。
- 统一父子预算及模型请求扣减。
- 实施主任务与 Worker 差异化收敛参数。
- 禁止通过重新委派规避探索限制。
- 保留用户澄清和未知副作用优先级。

### Phase 4 — 提取 ScopedWorker

- 提取单 Worker 执行逻辑。
- 统一 WorkerSpec、WorkerReceipt。
- 合并工具权限过滤。
- Explore、Distill、Parallel 迁移到相同执行内核。
- 移除已无调用方的专属执行逻辑。
- 保留现有两个公开工具入口。

### Phase 5 — 上下文复用和并行优化

- 增加 Run 内挂起和恢复。
- 增加权限与资源版本重新校验。
- 优化模型推理配置。
- 优化按完成顺序汇总。
- 控制并发、缓存和任务回收。

### Phase 6 — 整体验收

- 执行全部后端测试。
- 执行桌面端仓储及资源隔离测试。
- 执行生产构建。
- 使用同任务、同模型、同配置进行前后性能对照。
- 清理旧分支、重复逻辑和无效配置。

每个阶段应可以单独验证，禁止在旧执行路径与新执行路径之间长期维护两套完整实现。

---

## 十一、测试与验收标准

### 11.1 必须通过的功能测试

| 测试场景 | 验收条件 |
|---|---|
| 简单问答 | 不新增 Worker 或额外模型请求 |
| 单次大型 JSON | 默认不启动 Distill |
| Explore 超过 4000 Token | 有效结论及来源仍然存在 |
| 空摘要 | `hasSummary=false` |
| 部分资料被读取 | 未覆盖资料不能标记为已完成 |
| 多次读取不同资料但无进展 | 主任务触发重新决策 |
| Worker 持续无目标进展 | 在局部预算耗尽前进入收尾 |
| Worker 返回大量新资料 | 不自动重置主任务探索计数 |
| Worker 解决明确证据缺口 | 主任务能够认定有效进展 |
| 多 Worker 同时请求模型 | 不突破根任务配置预算 |
| Worker 预算耗尽 | 不追加无授权额度的总结请求 |
| Worker 尝试创建 Worker | 被拒绝 |
| Worker 读取未授权 ref | 被拒绝 |
| Worker 恢复时权限缩小 | 旧权限立即失效 |
| 无变化重复 Resume | 不产生新的模型调用 |
| Resume 后累计预算 | 不重置 |
| 父任务取消 | 所有 Worker 停止并释放 |
| 超时或外存失败 | 返回真实 Partial 或 Failed |
| 现有 ask / plan / craft | 保持既有产品行为 |
| 已有范围授权和继续机制 | 不发生回归 |

### 11.2 性能指标

优先复用现有 Trace 和 metrics，补充必要的父子关联统计。

| 指标 | 验收目标 |
|---|---|
| 总任务耗时 | 复杂任务对照样本中位数下降 |
| 首次有效进展耗时 | 不劣化 |
| 模型请求总数 | 同等完成质量下减少 |
| 自动 Distill 调用次数 | 默认路径为 0 |
| 无变化 Resume 请求次数 | 0 |
| 重复原始资料读取次数 | 下降 |
| Worker 超额预算次数 | 0 |
| Worker 递归派发次数 | 0 |
| 未授权资源读取次数 | 0 |
| 无有效结论的已总结资源数 | 0 |
| 最终任务完成率 | 不下降 |
| 验收通过率 | 不下降 |

性能对照分别覆盖简单任务、重型只读分析、多资料并行、重复修改和无进展探索。

每类真实模型任务至少重复执行 3 次，比较中位耗时、模型请求、未缓存输入 Token、推理 Token 和交付质量。对缓存预热和冷启动分别记录。

无法访问真实模型时，只报告确定性回放和测试结果，不宣称已经获得实际性能提升。

### 11.3 工程验证

```powershell
npm run backend:test
node --test tests/repository.test.mjs
npm run build
git diff --check
```

补充执行 ScopedWorker、Explore、Parallel、Convergence、InfoGain、资源权限及预算相关的定向测试。

### 11.4 V1 P0 最小修复约束与实施状态

| 编号 | 修复项 | 核心约束 | 对应验收用例 | 状态 |
|---|---|---|---|---|
| P0-1 | 统一 Worker 资源授权边界 | `authorized_refs = requested_refs & trusted_parent_refs`（仅采信宿主/运行时可信记录，不信任模型提交或未验证 `contextResources`）；消除 `None` 跳过检查；Explore 与 Parallel 统一 `permitted_refs = authorized_refs \| own_refs` 校验，禁止借 `parentRunId` 越权读取 | T01, T02, T03 | 已完成（测试通过） |
| P0-2 | 修复 Resume 错误复用 | 恢复前校验 `runId`、`profileId`、`chatId`、`workspaceId`（缺失时校验规范化 `workspacePath`）；比较 `objective`、`resultSchema`、`role`、`systemHint`、`reasoningEffort`、`modelId`、`confirmedConstraints`、`skillRefs`/内容版本、`imageRefs`/版本、资源授权与版本；缓存返回前执行 JSON Schema 终审；重建时继承已消耗预算 | T04, T05, T06, T07, T08 | 已完成（测试通过） |
| P0-3 | 保证主任务最后两次模型请求 | `ExecutionLedger` 在预算锁内对每次模型请求执行原子准入检查与扣减；Worker 触及根预算最后 2 次预留额度时直接拒绝（不计费、不留运行中记录），涵盖普通请求、Explore、总结压缩、Resume 与并发场景 | T09, T10 | 已完成（测试通过） |
| P0-4 | 修复任务收敛与完成状态混淆 | 停止原因（`stopReason`/`softLandReason`）与实际任务缺口（`openItems`）严格分离，收敛引擎不再向 `openItems` 写入系统停止说明；状态机基于真实缺口/冲突/交付项/待办/视觉验收综合判定 `completed` 或 `incomplete` | T11, T12 | 已完成（测试通过） |
| P0-5 | 基于真实读取记录判断资源覆盖 | 移除基于 `findings`/`sourceRefs` 文件名匹配与 `status == "completed"` 的全覆盖推断；基于 `guard_reads` 产出的运行时 `verifiedReads`/`sources` 按 `skillId` + 完整规范化相对路径 + 版本匹配覆盖范围；未知版本不得标记已覆盖；仅缓存已验证覆盖文件，部分命中时仅补读缺失文件 | T13, T14, T15, T16 | 已完成（测试通过） |
| R1-1 | 第一阶段回归修复收敛 | 外存引用集合 JSON 安全序列化（检查点后可授权访问）；删除历史 Trace 自动授权；删除重复 `_exploreResultCache`；修复连续重建预算恢复；强制临时 Worker 上限 4 次、Run 内 Worker 上限 8 次；Resume 缓存判断先于派发额度扣减；清理无调用方的 `distill_agent.py` | T17～T30（回归覆盖） | 已完成（测试通过） |
| R1-2 | Skill 完整加载与自动委派 | 统一 `reference_router.py` 整文件容量判断（覆盖启动预加载、`skill_read` 单/多文件、自动 Explore 与 `skillRefs`）；删除 Skill 切片参数与序列化截断/外存旁路；大型 Skill/参考文件自动委派只读 ScopedWorker 并保留主任务执行契约；Worker 容量不足明确失败不截断不递归；同版本 Resume 复用、版本变化失效；普通工具大结果保留结构元信息 | T31～T40 | 已完成（测试通过） |

#### 新增验收用例明细（T31～T40）

| 编号 | 验收场景 | 正确结果 | 状态 |
|---|---|---|---|
| T31 | 小型 Skill | 主任务完整加载，不启动 Worker | 已通过 |
| T32 | 大型 Skill 超过主任务可用容量 | 自动启动 ScopedWorker | 已通过 |
| T33 | Skill 参考文件超预算 | Worker 整文件读取 | 已通过 |
| T34 | Skill 传入范围读取参数 | 返回兼容错误，不返回切片；`tool_result_read` 禁止读取 Skill 外存 | 已通过 |
| T35 | 多文件总量超限 | 按完整文件分配，不截断单个文件 | 已通过 |
| T36 | Worker 处理超大单文件 | 容量不足时明确失败，不截断、不递归；读取失败不静默跳过 | 已通过 |
| T37 | 同一版本大型 Skill 持续分析 | 按现有 `run_scoped` Resume 条件复用（0 次模型调用） | 已通过 |
| T38 | Skill 文件版本变化 | 不复用旧分析结果，重新执行 | 已通过 |
| T39 | Worker 分析 Skill 后主任务执行 | 必要执行契约保持有效，三种加载状态严格分离 | 已通过 |
| T40 | 普通工具大结果外存 | 保留 `_build_offload_outline()` 结构元信息，检查点后引用仍可授权访问 | 已通过 |

- 工程回归状态（Phase 0 基线）：
  - `npm run backend:test`：585/585 通过（exit code 0）。
  - `node --test tests/repository.test.mjs`：60/60 通过（exit code 0）。
  - `npm run build`：通过（exit code 0）。
  - `git diff --check`：通过（exit code 0）。
  - `npm run test:baseline`：确定性集成脚本执行结果 19/28（现存 `artifact-actions-and-preview`、`host`、3 项 Python 集成测试及 `eval`/`ask-user` smoke 全部通过；其余 9 项因仓库中历史测试文件 `tests/browser-eval.test.mjs`、`tests/browser-tools-phase1.test.mjs` 等已不存在而未匹配，非 V1 回归）。
- 真实模型性能对照与 KV Cache 命中率对照：**待验证**（当前执行环境无模型 API Key 与外网访问，按 §11.2 仅记录确定性验证结果，不宣称已获得真实模型性能提升；需在真实模型环境下单独采集五类任务×3 次对照数据）。

---

## 十二、下一阶段边界

V1 完成并获得实际运行数据后，再评估开放 Worker 写入。

后续设计见 [ScopedWorker V2 受控写入启动方案](./scoped-worker-write-v2.md)。

下一阶段仅优先考虑：

- 主 Agent 和 Worker 共享真实写入授权。
- Run 内串行写操作。
- 调用前重新校验目标范围。
- 写入事实同步至父任务。
- 未知副作用恢复。
- 工具原生版本校验。
- 写后验证。

在出现真实并发写冲突需求之前，不开发 ArtifactRegistry、Lease TTL、跨 Worker 审批或 Patch Pipeline。

---

## 十三、最终架构决策

此次重构的最终形态为：

```text
DV-AGENT Runtime
│
├── Main Agent
│   ├── ask / plan / craft
│   ├── Direct Execution
│   ├── Task Decision
│   └── Final Delivery
│
├── ScopedWorker
│   ├── Independent Context
│   ├── Scoped ToolRegistry
│   ├── Configurable Reasoning
│   ├── Local Convergence
│   ├── Suspend / Resume
│   └── Structured Receipt
│
└── Shared Runtime
    ├── AgentExecutor
    ├── ExecutionLedger
    ├── Permission and Scope Guard
    ├── Context Assembly
    ├── Result Offload
    ├── InfoGain
    └── Convergence
```

**Explore、Distill、Parallel 是不同任务的调用方式，统一由 ScopedWorker 执行。主 Agent 负责用户目标，Worker 负责有限子目标，Runtime 负责确定性的权限、预算、上下文和收敛。**

整个重构以实际任务完成质量、执行耗时和总模型消耗作为最终验收依据，保持业务无关、最小必要抽象和稳定的现有产品行为。
