# Electron 与 Python 架构（0.4.0）

## 职责与通信

Electron 是业务数据的唯一持久化入口。主进程管理窗口、浏览器、权限、配置和 safeStorage；专用 Node Worker 使用内置 node:sqlite 管理数据库，避免同步数据库操作阻塞界面。Repository 提供异步业务方法，主进程仅缓存配置，不缓存全量聊天和任务；TabStore 只是数据库适配器。

Python 只接收执行配置及目标会话完整上下文。TaskRuntime 管理最多 5 个并发 RunSession，每个 Session 持有独立 RunContext、检查点锁及预算，完成后释放；Executor 和 ToolRegistry 负责模型、网页、技能与 MCP。Python 没有应用数据目录或数据库连接。技能目录仍可读取文本，MCP 服务按自身行为运行。

执行模式、工具分类、任务完成判定、页面归属及只读子任务的当前约定见 [执行内核](execution-kernel.md)。Electron 仍是配置和业务状态的唯一持久化入口；新增字段保存在已有 JSON payload 中，不新增数据库表。

双向协议保持 v2：标准输入输出传输 UTF-8 NDJSON，请求按 id 关联，单帧上限 16 MiB；stdout 仅协议，stderr 与凭据隔离。Electron 启动 Python 子进程，不监听本地 HTTP 端口。旧连接由 BackendBridge 的连接代次过滤。

| 方向 | 接口 |
|---|---|
| Electron → Python | initialize、config.update、run.start、chat.stop、run.permission、model.test、skill.inspect/read、mcp.test、shutdown |
| Python → Electron | credential.model/mcp，按配置 ID 获取执行所需真实凭据 |
| Python → Electron | run.checkpoint，递增 sequence、当前 chat 和 run；提交成功后返回 sequence |
| Python → Electron | run.register/cancel/end、browser.run、authorization.request |
| Python → Electron 事件 | delta：runId、chatId、messageIndex、累计 content；state：当前执行及 MCP 状态 |

配置管理、聊天历史在 Python 离线时可用，模型和工具执行需后端就绪。

## 数据结构与事务

数据库为 data/dv-agent.sqlite，结构版本通过 PRAGMA user_version 管理，当前为 2；启动时事务升级 v1，保留原有数据。

| 表 | 内容 |
|---|---|
| models、skills、mcp_servers | 独立配置记录及排序 |
| credentials | 按类型与配置 ID 保存的凭据密文 |
| conversations | 会话元数据 |
| messages、traces | 独立消息和轨迹，稳定行 ID、所属会话及顺序 |
| runs | 任务、状态、检查点和历史关联 |
| conversation_pins | 对话置顶状态，关联对话并级联删除；独立于 Python 检查点 |
| browser_tabs、metadata | 标签顺序、URL、选中标签/会话、结构及迁移状态 |

可变结构与原有字段按行保留在 JSON payload，模型名称、模型名、Base URL、会话标题、模型关联，以及任务状态、模型关联和检查点另有 SQL 生成列，可直接查询。索引覆盖会话/任务时间排序、任务状态、会话关联及消息顺序。不是把全部数据放进数据库的一个 JSON 字段。

Worker 使用参数绑定、外键、WAL、synchronous=FULL 和 5 秒 busy_timeout。配置、任务开始、检查点和会话删除分别以事务提交。删除会话一并删除消息、轨迹和关联任务；删除模型保留聊天与历史。迁移保留已有孤立任务。

凭据用 safeStorage 在主进程加解密，Worker 只保存密文。界面只返回 hasKey / hasSecrets，Python 通过配置 ID 获取真实 Key。数据库中的聊天和工具结果是明文，未提供整库加密。浏览器登录、Cookie、网站存储仍由 Chromium 的持久分区管理。

正常退出等待任务停止、流式批次与标签保存完成，再关闭数据库。Worker 异常退出会拒绝在途请求、停止执行并提示存储不可用。数据库损坏或结构版本高于程序支持版本时拒绝启动，不覆盖为空库。清理脚本保护数据库、WAL 和 SHM 文件。

## 一次性迁移

首次启动读取当前 models.json、browser-v2.json、runs.json、tabs.json。未完成的 v1/v2 JSON 检查点先在内存校验并覆盖，不修改源文件。旧 AppData 和更早的内嵌模型/标签格式不再导入。

单个事务导入全部业务记录和原凭据密文；核对规范化 SHA-256 内容摘要、顺序与数量，执行 integrity_check 和 foreign_key_check，通过后提交初始化标记及待清理文件哈希。明文 Key 导入必须先通过全部数据校验，再经 safeStorage 加密。

事务成功后校验全部源文件哈希，再立即删除旧 JSON、检查点和对应临时文件，不创建备份。删除失败或中途退出时，下次启动继续清理，不重复导入；源文件变化则停止删除并报错。导入失败保留源文件。已初始化的数据库不再读取 JSON，因此不能通过重建旧文件修改模型配置，也不能用旧版本程序打开迁移后的目录。

## 界面查询接口

- state：配置标记、当前任务、activeChat、浏览器、权限和后端状态，不包含历史消息或任务数组。Electron 补充 window: {maximized:boolean}；窗口状态变化通过 app:event 的 {type:'window-state',maximized:boolean} 单独同步，不触发聊天刷新。
- chat.list({query?,cursor?})：返回 {items,nextCursor}，每页 50 条；全量标题字面包含搜索，英文忽略大小写。列表项含 pinned，按置顶、更新时间和 ID 降序，游标为 [置顶 0/1,时间,ID]，搜索或置顶改变后需重置分页。
- chat.pin({id,pinned})：Electron Worker 保存置顶状态，不改变更新时间，不依赖 Python 在线。
- run.list({cursor?})：每页 50 条，按创建时间和 ID 降序，游标为 [时间,ID]。
- chat.get({id,messageBefore?,traceBefore?})：会话元数据及 messages、traces；两者均为 {items,nextCursor}，默认最近 100 条，页内按顺序升序，数值游标为排他的消息/轨迹位置。
- 消息和轨迹返回 _id、_position，用于界面稳定合并。列表可加载更多，消息和轨迹可加载更早记录。
- chat.select({id}) 持久化当前会话；创建与删除也维护选择。run.get({runId}) 查询单个任务。

普通状态刷新不读取全量历史。执行时仅加载目标会话完整消息给 Python，当前仍限制一次一个任务，不新增多窗口或并行任务功能。

## 检查点与恢复

Electron 先在事务中保存用户消息与 pending 任务，再发送 run.start。Python 在模型循环及每次工具执行前提交检查点；Electron 校验 runId、chatId、modelId 和 sequence，只局部更新相关会话发生变化的消息、轨迹及任务，在同一事务提交后 ACK。重复序号幂等，跳号、过期任务拒绝。提交失败时撤销授权并停止后续工具。

流式文字先在界面叠加展示，约每 500 毫秒只保存当前回复行；完成、失败、取消保存最终检查点。强制退出可能损失最新未提交批次，磁盘故障不属于这一时间保证。

恢复时将 pending/running/waiting_permission 标记 interrupted，补充未完成工具的“结果未知”，修复执行中轨迹；不自动继续任务，也不重放网页写入。

## 扩展与发布

后续智能体和工作流定义仍由 Electron 保存，再交给 Python Executor 执行。本次不创建未使用的智能体/工作流表。保留 runId、取消、网页授权、任务标签绑定和每轮 20 次工具限制。

Python 3.14 x64 与锁定依赖通过 PyInstaller onedir / console 打包，放入 resources/backend。Windows Job Object 约束后端和 MCP 子进程。安装包和免安装版不依赖系统 Python；开发可指定 DV_AGENT_PYTHON，正式包固定使用内置后端。
