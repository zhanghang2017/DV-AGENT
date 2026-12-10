# DV-AGENT Harness 运行时架构文档

本文档记录 DV-AGENT（v0.4.x+）的 **Agent Harness（执行护栏、上下文工程与熔断降级系统）** 设计，用于指导后续在熔断策略、上下文管理、预算控制与多页签隔离方面的迭代修改。

2026-12-10：已补齐工具调用时的模式检查、MCP 显式分类与逐工具授权、Todo 显式完成、结构化验收、标签页独占归属及只读 worker。自动摘要计入任务配额，有效执行时限覆盖等待中的调用。完整行为与兼容说明见 [执行内核](execution-kernel.md)。软着陆仅表示停止继续调用工具，不表示任务目标成功；未满足完成条件的任务保留失败终态。

---

## 1. 核心设计原则

1. **零配置全自动托管（方案 A）**
   - 不在前端 UI 暴露 Token 清理阈值、保留工具数、单工具调用上限或熔断次数等底层参数；前端设置页只保留模型连接、技能、MCP 与授权安全模式。
   - 后端 `ExecutionLimits` / `toolLimits` 仍保留 JSON 配置字段兼容性（[data-validation.ts](file:///d:/project15/DV-AGENT/src/desktop/data-validation.ts)），供自动化测试或配置文件微调使用。
2. **窗口百分比自适应 + 真实 Usage 校准**
   - 所有上下文阈值均基于当前模型的 `contextWindow` 按比例动态计算，彻底消除固定数字对小窗口（32k）或超大窗口（200k/1M）模型的不适配。
   - 利用模型返回的真实 `promptTokens` 作为锚点，与新增消息的字符启发式估算叠加，降低长对话估算漂移。
3. **局部熔断优先，软着陆收尾兜底**
   - 尽量不因单次或局部工具死循环而杀死整轮对话；优先在工具层面拦截并引导模型换路，预算耗尽或严重停滞时尽量留出最后一次无工具请求让模型向用户总结收尾。

---

## 2. 四层熔断与优雅降级架构

```mermaid
flowchart TD
    subgraph L2["第 2 层：上下文水位自愈 (runtime.py + compact.py)"]
        A1["每轮请求前：混合 Token 校准<br/>(上轮真实 promptTokens + 新增消息估算)"] --> A2{">= 68% usable_limit?"}
        A2 -- 是 --> A3["L2a: clear_tool_results 清理旧工具输出"]
        A3 --> A4{">= 85% usable_limit?"}
        A4 -- 是 --> A5["L2b: compact_history(auto=True) 自动增量摘要"]
        A2 -- 否 --> B1
        A4 -- 否 --> B1
        A5 --> B1
    end

    subgraph L3["第 3 层：预算与停滞软着陆 (runtime.py + execution.py)"]
        B1{"到达最后 1 次配额 / 95% 时限 / 连续停滞 >= 14 轮?"}
        B1 -- 是 --> B2["置 final_reply = True（清空 tools）<br/>留最后 1 次请求让模型优雅总结与汇报阻塞"]
        B1 -- 否 --> C1["正常流式调用模型"]
    end

    subgraph L1["第 1 层：工具调用前熔断拦截 (runtime.py + execution.py)"]
        C1 --> D1{"tool_calls 逐个检查"}
        D1 -- "同参连续失败 >= 4 次" --> D2["跳过真实执行，返回熔断错误 JSON<br/>trace 标记『已熔断』，强制模型换路"]
        D1 -- "同工具连续失败 >= 6 次" --> D3["加入本轮 disabled_tools，后续不再下发"]
        D1 -- 放行 --> D4["执行工具 + 剩余上下文感知的动态外存截断"]
    end

    subgraph L4["第 4 层：运行时兜底与 UI 呈现 (TaskRuntime._execute + execution-view.js)"]
        B2 -. "收尾也失败或工具内硬超时" .-> E1["TaskRuntime._execute 捕获 BudgetExceeded<br/>保留 taskState 并提示『可发送新消息继续』"]
        D2 -.-> E2["traceTiming 展示『已熔断』状态"]
    end
```

### 各层职责与代码索引表

| 层级 | 代码位置 | 触发条件 | 降级/熔断动作 | 用户可见表现 |
| :--- | :--- | :--- | :--- | :--- |
| **第 1 层：工具局部熔断** | `packages/ai/dv_agent/execution.py` (`check_call_circuit`, `record_call_outcome`)<br/>`packages/ai/dv_agent/runtime.py` (`AgentExecutor.execute` 工具循环) | - 同 `(identity, args)` 连续失败 **3 次**<br/>- 同 `(identity, args)` 连续失败 **>= 4 次**<br/>- 同一工具连续失败 **>= 6 次** | - 3 次：注入 `[执行反馈]` 警告<br/>- 4 次：不执行工具，返回 `circuitBroken: true` 错误 JSON<br/>- 6 次：加入 `disabled_tools` 本轮停用 | Trace 显示 `已熔断（重复失败已拦截）`，模型自动换路或说明阻塞 |
| **第 2 层：上下文自愈** | `packages/ai/dv_agent/compact.py` (`resolve_context_budget`, `compact_history`)<br/>`packages/ai/dv_agent/runtime.py` | - 水位达 `usable_limit` **68%**<br/>- 清理后仍达 **85%**<br/>- 单次工具返回超动态内联上限 | - 68%：清理旧工具结果，保留最近 4 轮<br/>- 85%：后台自动分块增量摘要<br/>- 超内联上限：外存 `toolResult.save` 仅保留预览 | 全程静默自愈，不再因切换小窗口模型直接报 `CONTEXT_LIMIT` |
| **第 3 层：软着陆收尾** | `packages/ai/dv_agent/execution.py` (`should_soft_land`, `check_budget_watermark`)<br/>`packages/ai/dv_agent/runtime.py` | - 预算达 **80%** 或同工具连续 **8/12** 轮<br/>- 剩最后 **1** 次请求 / **95%** 时限 / 连续 **14** 轮停滞 | - 80% / 8 轮：注入 `[预算提醒]` / `[收敛提醒]`<br/>- 临近耗尽：置 `final_reply = True` 清空工具列表，允许模型做最后总结 | 模型输出阶段性进度、已完成项与下一步建议后优雅结束 |
| **第 4 层：运行时兜底** | `packages/ai/dv_agent/runtime.py` (`TaskRuntime._execute`)<br/>`src/ui/execution-view.js` | 工具执行期间硬超时或收尾请求仍抛 `BudgetExceeded` | 捕获异常，设置 `stopReason = 'budget_exhausted'`，汇总 `taskState` | 对话流输出任务笔记进度与“可发送新消息继续” |

---

## 3. 自适应上下文水位公式

位于 `packages/ai/dv_agent/compact.py` 的 `resolve_context_budget(model_config, tool_clear_overrides=None)`：

- **总窗口**：`window = context_limit(model_config)`（默认 `131072`，最低 `4096`）
- **输出预留**：`output_reserve = min(16384, max(4096, int(window * 0.12)))`
- **可用输入上限**：`usable_limit = max(4096, window - output_reserve)`
- **L1 清理水位**：`trigger = int(usable_limit * 0.68)`，`clear_at_least = max(2000, int(usable_limit * 0.15))`，`keep = 4`
- **L2 自动摘要水位**：`auto_compact_trigger = int(usable_limit * 0.85)`
- **动态工具输出内联上限**（`runtime.py`）：
  `remaining_tokens = max(2000, usable_limit - current_tokens)`
  `inline_limit = min(24000, max(4000, remaining_tokens * 2))`

> 注：如果用户配置文件或测试中显式传入了非默认 `toolClearTriggerTokens` / `toolClearKeepRecent` / `toolClearMinTokens`，`ExecutionLedger.tool_clear_overrides` 会将其标记为 `explicit_*`，并由 `resolve_context_budget` 优先应用（上限 clamp 到 `usable_limit`）。

---

## 4. 并发与隔离模型

- **多页签会话隔离**：`TaskRuntime.runs`（`packages/ai/dv_agent/runtime.py`）以 `runId` 为粒度隔离 `RunSession`、`ExecutionConfig`、`ExecutionLedger`、`ResponseClock` 与 `checkpoint_lock`，并发上限 `MAX_CONCURRENT_RUNS = 5`。
- **并行子任务隔离**：`_run_parallel_tasks` 为每个子任务构建 `_build_worker_registry(source_registry)`，剔除 `_PAGE_MUTATING_TOOLS` 与递归调度工具（`parallel_tasks`、`task_state_update`、`task_state_read`），单子任务默认限制 `maxModelRequests <= 8`、`maxActiveMs <= 180000`。
- **不可信内容边界**：`browser_read`、`browser_eval`、`tool_result_read` 的返回值统一经 `_wrap_untrusted_content` 包裹随机 `nonce` 的 `<untrusted_page_content>` 标签，隔离网页 Prompt Injection。

---

## 5. 后续扩展点索引

1. **按工具类型差异化熔断阈值**：目前同参失败 `4` 次、同工具 `6` 次为全局统一阈值；后续可在 `ToolRegistry` 注册元数据中按只读/写操作区分阈值。
2. **WorkBuddy 后台长任务档位**：若后续引入定时/后台自动化任务，可在 `executionLimits` 的 `maxActiveMs` / `maxModelRequests` 上提供任务级预设，无需修改核心 4 层降级链路。
3. **语义级停滞检测**：当前 `tool_streak >= 14` 基于工具身份连续性；后续可结合输出内容哈希或页面 URL/DOM 变化度判断“真实无进展”。
