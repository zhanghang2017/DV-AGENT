# ScopedWorker V2 受控写入启动方案

**状态：V2 主体实现与 Review 收尾修复（2 项 P0 + 3 项 P1 + W01–W24 确定性验收）已完成，默认保持 `workerWriteDelegation=false`（V1 只读行为）；真实模型对照与写入任务验收待在真实模型环境下完成后再正式启用。**

## 1. 只增加一种能力

主任务可以把已获授权的部分写操作委派给 Worker。首批仅支持会话工作区内新建和精确编辑文本文件。主任务保留最终提交和验收权。现有 Worker 默认只读，探索和自动分析路径保持只读。

沿用 [Codex 的并行任务建议](https://developers.openai.com/codex/subagents/) 和 [Claude Code 的子代理工具权限设计](https://code.claude.com/docs/en/sub-agents)。读取可以并行，同一 Run 的受控写入串行执行。

## 2. 复用现有执行链路

| 层次 | 最小改动 |
| --- | --- |
| 委派与工具注册 | 复用 `WorkerSpec.scope_id` 和 `allowed_tools`。Worker 最终写入权限严格取 `Runtime 显式授权范围 ∩ 主任务委派范围 ∩ 工具描述符允许范围`。授权来自 Runtime，模型参数和摘要不能授予权限。 |
| 执行 | 主任务与 Worker 共用父 Runtime 的一个异步互斥锁（`write_lock`），统一通过单点 `try/finally` 管理锁生命周期。只包住实际写操作、验证和事实记录，不包住模型调用、委派或整轮任务。 |
| 工具与宿主 | 工具描述符负责解析真实目标，适配器负责版本条件、执行、严格结果验证与标准证据引用输出；宿主 `ArtifactsStore` 负责目标文件级互斥与条件提交。 |
| 结果交接 | 复用父任务执行事实、未知副作用记录与 `WorkerReceipt.sourceRefs`。Worker 总结失败或被取消也不能丢失已发生的写入；父任务事实同步异常时保守记录未知状态并阻断后续盲目写入。 |

**禁止业务渗透。** 核心层只处理能力、授权范围、资源引用、版本和执行证据。不得根据工具名、文件类型、任务关键词或业务字段（如 `name`、`digest`、`workspace:` 前缀拼装）决定权限与证据格式。具体规则留在工具描述符和适配器内，不增加提示词补丁。

### Runtime 显式授权来源与交集规则

- 委派创建（`parallel.py`）、Resume 复核（`parallel.py`）和执行前门禁（`capability_contracts.py`）统一复用 `get_active_scope_targets()`，严禁无授权时回退使用模型传入的 `writeTargets`。
- 父任务缺少有效授权、授权失效、身份/工作区变化或处于 `ask`/`plan` 只读模式时，Worker 保持只读，不生成写入授权；Resume 时必须重新校验当前父任务授权，禁止沿用失效快照。
- `ask_user` 可信目标来源：
  - **已有文件**：复用宿主 `artifact.read` / `artifact.list` 返回的可信资源记录（`trustedResourceIds`）。
  - **新建文件**：复用 Runtime 已确认交付目标（`deliverables`），或经工作区适配器规范化校验后通过 `register_workspace_candidate_target()` 登记为候选目标（`trustedCandidateTargets`），再经 `ask_user` 用户确认进入 `confirmedConstraints`。候选目标仅用于确认，不能直接授予写权限，不开放目录通配授权。

### 两层锁的职责边界

| 层级 | 保护范围 | 职责 |
| --- | --- | --- |
| 父 Runtime 写锁（`write_lock`） | 同一 Run | 协调主任务与 Worker 的受控写入顺序、取锁后授权/取消/未决副作用复核、执行事实同步；统一 `try/finally` 释放，等待期间取消不误释他人锁。 |
| 宿主目标锁（`ArtifactsStore`） | 同一宿主内的同一目标文件 | 按规范化真实存储路径（含 Windows 大小写归一）串行化普通写入、追加、排他创建（`wx`）与条件编辑（读版本→校验→原子替换→写后核验），空闲自动清理，不同文件不互相阻塞。 |

> **已知边界**：宿主目标锁仅保证经过该宿主协调的写入原子串行。对于外部进程直接修改文件的场景不承诺原子条件提交；无法保证该边界的存储环境继续保持禁止委派编辑。

### 一次写入与适配器证据契约

1. 取得父 Run `write_lock` 后，重新检查取消状态、未决副作用、当前父任务授权和实际目标；授权缩小、撤权或取消时直接拒绝且不调用宿主。
2. 宿主在目标锁内按预期版本/摘要/存储作用域执行并核验结果；版本冲突返回 `VERSION_CONFLICT` 且保持原内容，写操作不复用历史结果缓存。
3. 工作区适配器对受控写路径执行严格写后验证：明确要求 `meta.get("verified") is True`、有效 `version`/`digest`/`storageScope`、返回目标与授权目标一致，以及新建内容摘要匹配；验证失败或缺失时不生成成功证据、不认定完成，已发请求进入现有未决副作用恢复机制。
4. 适配器输出标准证据引用（`{"verifiedWrite": True, "sourceRefs": ["workspace:<name>@<version>"]}`），核心执行器仅从可信工具输出原样提取 `sourceRefs` 传递给 `WorkerReceipt`，不拼装工作区格式。
5. 释放锁前同步父任务事实与未决副作用；若事实同步本身异常，保守向父/子任务记录未知副作用并在 `finally` 中释放锁。

## 3. 首个适配器的边界

以下约束仅在工作区适配器（`workspace_tools.py`）和宿主（`src/desktop/artifacts.ts`）实现：

| 操作 | Worker 可用条件 |
| --- | --- |
| `artifact_write` | 仅新建 UTF-8 文本，宿主以排他创建（`wx`）保证同名失败，禁止追加和覆盖；写后核对 `verified=True`、版本、作用域、目标名与内容摘要。 |
| `artifact_edit` | 仅精确编辑已通过 `artifact_read` 读取的可信目标；提交时校验 `expectedVersion`/`expectedDigest`/`expectedStorageScope`，宿主目标锁保护下完成原子替换与摘要核验。 |

目标绑定当前身份、会话、实际存储位置和规范化后的资源名。当前 Run 使用草稿时，只允许写本 Run 草稿；若读取回退到会话文件（`fallbackToSession`），禁止跨草稿与会话原件编辑。暂不开放执行脚本、提交产物、用户本地文件、浏览器和外部 MCP 写入。

## 4. 实施与验收清单

- [ ] **基线（真实模型对照待验）**　工程确定性基线已完成；当前执行环境无模型 API Key 与外网访问，V1 §11.2 五类真实模型任务×3 次对照及冷/热缓存记录待在真实模型环境中补采。
- [x] **授权收紧与候选登记（P0 / W01–W03, W13–W16, W23）**　默认关闭 `v3Flags.workerWriteDelegation=false`。删除无授权回退，统一交集校验与 Resume 重检，补齐新建文件可信候选目标登记与 `ask_user` 确认流；通过 W01–W03、W13（无父任务授权保持只读）、W14（父授权失效或工作区/身份变化拒绝）、W15（排队期间缩权或取消不调用宿主）、W16（Resume 后原授权失效禁写）、W23（候选目标确认创建成功、未批准目标拒绝）。
- [x] **并发串行与宿主目标互斥（P0 / W04–W08, W17–W19）**　`ArtifactsStore` 新增目标文件级互斥锁并提取私有 `writeUnlocked` 避免重复加锁；通过 W04/W05（Run 级写串行、只读并行）、W06（排他创建）、W07（过期版本冲突）、W08（草稿/会话作用域隔离），以及基于真实 `ArtifactsStore` 与确定性并发门控的 W17（同版本并发编辑仅一个成功、另一个 `VERSION_CONFLICT`）、W18（普通写与条件编辑串行且旧版本不覆盖新版本）、W19（不同目标文件并发不阻塞）。
- [x] **去业务渗透、统一锁生命周期与严格验写（P1 / W09–W11, W20–W22, W24）**　移除核心执行器中 `name`/`digest`/`workspace:` 字段依赖，改为由适配器输出 `sourceRefs`；将 `write_lock` 收敛为单一 `try/finally`；收紧 `meta.get("verified") is not True` 严格验写。通过 W09–W11、W20（事实同步异常释放锁并保护未知状态）、W21（缺失 `verified`/版本/摘要不认定成功）、W22（通用工具非工作区 `sourceRefs` 原样传递）、W24（取锁前后取消无锁泄漏、无误释他人锁）。
- [ ] **启用与回退（真实模型写入验收待验）**　全量工程回归无新增失败：
  - `npm run build`：通过（退出码 0）
  - `npm run backend:test`：**606 / 606 通过**（含 `test_scoped_worker_write_v2.py` 21/21，覆盖 W01–W16、W20–W24 与 Resume 非缓存）
  - `node --test tests/repository.test.mjs`：**60 / 60 通过**
  - `node --test tests/artifact-actions-and-preview.test.mjs`：**11 / 11 通过**（含真实 `ArtifactsStore` 的 W06–W08 与 W17–W19）
  - `git diff --check`：通过（退出码 0）
  - `npm run test:baseline`：**17 / 28 通过**；未通过的 11 项中，9 项为仓库既有缺失/更名的历史测试项（`timed-out execution`、`active cancellation`、`explicit tab evaluation`、`DevTools connections`、`browser_read aggregates`、`browser_wait supports`、`browser_scroll supports`、`same-page form field`、`DesktopHost reuses`），2 项为沙箱内无法启动 Electron 的冒烟项（`eval`、`ask-user`），均不计为通过。
  - W12 已验证关闭开关恢复 V1 只读行为。真实模型五类对照及合法创建、精确编辑、授权拒绝、版本冲突、中断恢复验收完成前保持默认关闭。

本阶段继续冻结跨 Run Worker 持久化、ArtifactRegistry、Patch Pipeline、分布式锁/租约、独立权限管理系统、独立写入调度器、新增数据库表及业务专属提示词补丁。
