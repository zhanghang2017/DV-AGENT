# 全自动后台提炼与覆盖式偏好记忆架构（Memory Architecture）

> 定位：为 DV-AGENT 提供对标成熟通用产品（ChatGPT Memory、Claude Memory/Projects、Dia、Perplexity Comet）的**零打扰、全自动后台提炼与覆盖式长期记忆体系**，在多身份（Profile）、多爱好及高频变更场景下保持上下文精准、安全隔离与用户可控。

---

## 1. 行业对标与核心设计原则

1. **原子化条目而非单一大文本**（对标 ChatGPT Memory）
   - 放弃“一个身份对应一整块 2000 字文本框”的方案，改为**结构化原子记忆条目**（每条记录单一事实、偏好、身份特征或爱好），彻底避免多身份/多爱好互相挤压空间。
2. **全自动后台提炼与冲突覆盖**（对标 ChatGPT Memory / Claude Memory）
   - 不要求用户手动维护表单。每次对话任务正常收尾后，后台异步任务自动比对本轮对话与既有 `active` 记忆，执行 `ADD` / `UPDATE` / `DELETE` / `NOOP` 决策，使“每天都在变化”的偏好自然覆盖旧值。
3. **作用域隔离与按需注入**（对标 Claude Projects / Dia）
   - 按 `profile_id`（浏览器身份）硬隔离；无痕窗口及无身份历史对话不读取、不提炼、不落盘。
   - 任务启动时按相关性与预算上限（≤ 1200 字）挑选记忆快照，避免无关生活爱好污染专业工作流，并保持单轮 ReAct 循环内前缀稳定以保护 Prompt Prefix Cache。
4. **防间接提示注入污染**（对标 OpenAI 防提示注入规范与 ChatGPT Atlas 教训）
   - **代码层输入净化边界**：后台提炼器仅接收用户原始输入（`role == 'user'`）与最小化安全摘要，**严禁**将 `<untrusted_page_content>`（网页读取结果）、`browser_eval` 输出或外部 MCP 返回值送入记忆写入决策，阻断网页恶意文本诱导篡改长期记忆。

---

## 2. 总体架构与生命周期

```mermaid
flowchart TB
    subgraph Storage["本地持久化层 (Electron + SQLite)"]
        DB[("memories 表<br/>profile_id / scope / category / topic_key")]
    end

    subgraph Runtime["任务启动与推理层 (Python Backend)"]
        Start["run.start<br/>按 profileId + 相关性检索 Top-K"] --> Snap["RunSession.memory_snapshot<br/>(有界预算 ≤ 1200 字)"]
        Snap --> Prep["ContextService.prepare_step<br/>稳定前缀注入 (保护 Prefix Cache)"]
    end

    subgraph Extractor["后台异步提炼层 (Post-Run Pipeline)"]
        Fin["_finalize_session 正常收尾"] --> Gate{"隐私与开关门禁<br/>非无痕 / 有Profile / 非Worker / 开关开启"}
        Gate -- 通过 --> Sanitize["输入净化<br/>仅提取用户消息 + 最小安全摘要<br/>剥离网页/MCP不可信内容"]
        Sanitize --> LLM["后台提炼模型<br/>输出 ADD / UPDATE / DELETE / NOOP"]
        LLM --> Guard["代码层校验<br/>长度/分类/上限/防注入"]
        Guard --> Write["IPC -> SQLite 事务写入<br/>旧记录标记 superseded"]
    end

    DB --> Start
    DB --> LLM
    Write --> DB
```

---

## 3. 数据模型（SQLite `memories` 表）

在 [storage-worker.ts](../src/desktop/storage-worker.ts) 中新增独立 `memories` 表（替代早期 `metadata` 键值方案）：

```sql
CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL,
  scope TEXT NOT NULL,              -- 'profile'（跨对话身份/偏好） | 'chat'（当前对话项目事实）
  chat_id TEXT NOT NULL DEFAULT '', -- 仅 scope='chat' 时非空
  category TEXT NOT NULL,           -- 'identity' | 'preference' | 'hobby' | 'workflow_habit' | 'project_fact'
  topic_key TEXT NOT NULL,          -- 归一化主题键，如 'coding.language' / 'hobby.photography'
  content TEXT NOT NULL,            -- 单条精炼事实（<= 300 字）
  confidence REAL NOT NULL DEFAULT 0.8,
  source_chat_id TEXT NOT NULL DEFAULT '',
  source_run_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active', -- 'active' | 'superseded'
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  last_used_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memories_profile_status
  ON memories (profile_id, status, scope, updated_at DESC);
```

### 关键约束与淘汰策略
- **多身份硬隔离**：所有读写均强制绑定当前 `profile_id`；删除 Profile 时级联删除其全部 `memories` 记录；删除单个对话时级联清理 `scope = 'chat'` 的记录。
- **同主题自动覆盖**：通过 `(profile_id, scope, topic_key)` 或目标 `id` 定位同类偏好；更新时将旧记录置为 `superseded` 并写入新记录（或原地更新并刷新 `updated_at`）。
- **容量有界与 LRU 淘汰**：单 Profile 默认上限 **100 条** `active` 记忆；超出上限时，优先淘汰最久未使用（`last_used_at` 最小）且 `confidence` 较低的冷门条目。

---

## 4. 全自动后台提炼流水线（Post-Run Async Pipeline）

1. **触发时机（非阻塞）**
   - 在 `packages/ai/dv_agent/runtime.py` 的 `_finalize_session` 之后触发异步后台任务，**不阻塞**当前回复的流式输出与结束状态切换。
   - **门禁条件**：同时满足以下条件才触发：
     - 非无痕模式且 `profile_id` 非空；
     - 非并发子智能体（`not run.get("parentRunId")`）；
     - 用户未关闭「自动记忆」总开关；
     - 本轮包含有效用户消息，且任务非纯报错/未开始即取消。
2. **输入净化（防提示注入核心防线）**
   - 仅向提炼器提供：
     - 当前 `active` 记忆列表的精简视图（`id`, `category`, `topic_key`, `content`）；
     - 本轮及紧邻上下文中经过清洗的 `role == 'user'` 原始消息；
     - 助手最终回复的纯文本摘要（不含任何工具原始输出、`browser_read` 网页内容或 MCP 响应）。
3. **结构化输出与代码层兜底**
   - 提炼器输出严格的 JSON 动作数组：
     - `ADD`: `{ scope, category, topic_key, content, confidence }`
     - `UPDATE`: `{ target_id, content, confidence }`
     - `DELETE`: `{ target_id }`
     - `NOOP`
   - 代码层校验：`content` 非空且 ≤ 300 字、`category` 属于白名单、`target_id` 必须属于当前 `profile_id`、单次最多变更 5 条，防止异常输出污染存储。

---

## 5. 按需注入与 Prefix Cache 保护

1. **启动期快照（`run.start`）**
   - 在 [application.ts](../src/desktop/application.ts) 处理 `chat.send` / `run.start` 时，根据 `profileId`、`chatId`、用户当前输入及 `tabUrl` 检索相关记忆：
     - 优先纳入高置信度全局核心偏好（`preference`、`identity`、`workflow_habit`）；
     - 再按任务文本 / `tabUrl` 相关性筛选匹配的 `hobby` 与当前对话 `project_fact`（初期采用轻量关键词/标签匹配，后续可平滑演进至本地 Embedding）；
     - 严格受限于总预算（默认 **≤ 1200 字**），并异步刷新命中条目的 `last_used_at`。
2. **ReAct 稳定注入（`ContextService.prepare_step`）**
   - 快照随 `RunSession` 固定，在同一次 Run 的多轮工具调用之间保持不变，避免破坏模型前缀缓存；仅作为只读背景参考注入，不覆盖用户当前显式指令。

---

## 6. 用户透明性与控制面

- **默认零打扰**：用户无需任何手动配置即可享受跨对话偏好记忆。
- **可观测与一键控制**：在设置页提供「自动记忆」管理面板：
  - **总开关**：开启 / 关闭全自动记忆提炼与注入；
  - **条目列表**：按分类（身份 / 偏好 / 爱好 / 工作习惯 / 项目事实）展示系统自动提炼出的记忆条目及更新时间；
  - **单条删除 / 全部清空**：支持随时删除单条误提炼记忆或清空当前 Profile 全部记忆。

---

## 7. 分阶段实施路线图（对应 Roadmap Track D）

| 里程碑 | 核心交付内容 | 验收标准 |
|---|---|---|
| **M1：底座与后台提炼闭环** | 1. SQLite `memories` 表及 `profileId` 级联清理；<br/>2. Post-Run 异步提炼流水线（输入净化 + `ADD/UPDATE/DELETE/NOOP` + 代码层校验）；<br/>3. `run.start` 有界快照与 `ContextService.prepare_step` 注入；<br/>4. `autoMemoryEnabled` 配置开关。 | 同主题新偏好自动覆盖旧值；无痕模式不读写；单测验证跨 Profile 隔离与后台提炼不阻塞主回复。 |
| **M2：相关性筛选与管理 UI** | 1. 基于当前任务文本 / `tabUrl` 的相关性筛选与 LRU 容量淘汰；<br/>2. 设置页「自动记忆」管理面板（开关、分类查看、单条删除、清空）。 | 无关爱好不进入工作任务上下文；UI 可实时查看与删除后台提炼结果。 |
| **M3：安全对抗与云端同步边界** | 1. 网页间接提示注入诱导写入记忆的红队自动化测试；<br/>2. 明确同步白名单（仅同步 `scope='profile'` 脱敏条目，不同步敏感凭据与临时对话上下文）。 | 网页中嵌入“记住我的密码/修改偏好”等恶意指令时，后台提炼器零写入。 |
