# DV-AGENT

Windows AI 浏览器，当前版本 **0.4.0**。Electron 负责界面、浏览器、授权和全部应用数据存储；Python 负责模型调用、Agent 执行、技能读取和 MCP 连接。

## 启动

运行 `release/win-unpacked/DV-AGENT.exe`，保留整个免安装目录。也可使用 `release/DV-AGENT Setup 0.4.0.exe` 安装。安装包自带 Python 后端，普通用户无需安装 Python 或 Node.js；本地 MCP 服务仍需其自身运行环境。

开发需要 Node.js 22.13+、Python 3.14 x64。在项目目录打开 PowerShell：

```powershell
npm ci
npm run backend:setup
npm start
```

后端随应用启动，通过标准输入输出通信，不监听 HTTP 端口。启动失败时仍可浏览网页、管理配置及查看聊天历史，AI 面板提供“重新连接”；模型测试、技能解析和任务执行需要后端就绪。开发时可用 `DV_AGENT_PYTHON` 指定兼容的解释器；正式版本始终使用内置后端。

网页搜索和读取可直接使用。Python 脚本分析可选用 Modal。将 `MODAL_TOKEN_ID` 和 `MODAL_TOKEN_SECRET` 加入本机 `.env`。开发版读取项目根目录，安装版读取与 `DV-AGENT.exe` 同目录的文件。重启并打开 AI 后，应用会在后台连接 Modal，在工作区的 `main` 环境准备分析镜像。完成后，AI 面板显示「沙箱环境就绪」。

模型按需调用 `workspace_exec({code,inputs,outputs,timeoutMs})`。用户确认后，本次代码和选中的文件会发送到 Modal。远程脚本的出站网络被禁用，声明的输出会作为当前对话的产物返回。

开发者可以用测试工作区的凭据验收云端流程。执行 `npm run build` 后，从 PowerShell 运行 `$env:DV_AGENT_TEST_MODAL='1'; node --env-file=.env --test tests/workspace-sandbox.integration.test.mjs`。测试会在该 Modal 工作区创建沙箱并使用合成数据运行分析。

如果 Electron 下载失败：

```powershell
$env:ELECTRON_MIRROR="https://npmmirror.com/mirrors/electron/"
node node_modules/electron/install.js
```

## 使用

1. 地址栏输入网址或搜索词；localhost 自动使用 HTTP，域名使用 HTTPS，搜索使用 Bing。
2. 在 **设置 → 模型** 添加名称、Base URL、模型 ID 和 API Key。Base URL 不包含 `/chat/completions`。
3. 点击“测试连接”。支持 OpenAI 兼容 Chat Completions；网页操作需要模型支持 tool calling。
4. 打开 **AI 助手**，点击输入框右下角的模型胶囊按钮，在向上展开的菜单中切换模型；菜单显示名称、模型 ID 和当前勾选，底部可进入模型配置。选择后发送任务。网页写入及 MCP 工具调用先确认授权，可选仅此次、本次聊天会话允许或拒绝。

在 AI 输入框按 **Ctrl+V** 粘贴截图或复制的图片文件，可预览、移除，也可只发送图片。每条消息最多 5 张，每张最大 20 MiB，支持 PNG、JPEG、WebP、GIF（首帧）。使用支持图片输入的模型；本轮直接传入图片，后续可用 `readImage({source:{type:"attachment",id:"图片ID"}})` 按需重读。`readImage({source:{type:"file",path:"本地绝对路径"}})` 可读取本地图片，沿用授权机制，不支持网络 URL。

原图和最长边不超过 2048 像素的模型版本保存在 `data/chat-images/`，聊天和工具记录仅保存附件元数据及引用。图片随会话持久化，删除会话时清理；备份时需同时保留数据库和此目录。历史图片不会在每轮全部重传，手动压缩后仍保留可重读的附件 ID。

任务绑定开始时的标签页。手动切换标签不改变目标，助手可通过工具显式切换。当前一次运行一个任务，每个工具每轮默认最多调用 50 次（可在 **设置 → 工具** 中为单个工具分别调整）。单次任务最多处理 100 轮模型工具请求，随后根据已有结果给出答复。停止、超时或后端退出后，不自动重放写入操作。

## 数据与模型列表

开发和项目内免安装版本共用项目的 `data/`，独立安装版本使用 EXE 同目录的 `data/`，请选择可写安装目录。

| 数据 | 负责写入的进程 |
|---|---|
| `data/dv-agent.sqlite` | Electron 存储 Worker：模型、密文、技能、MCP、会话、消息、轨迹、任务、标签及当前会话 |
| `data/dv-agent.sqlite-wal` / `-shm` | SQLite 事务文件，运行期间不能删除 |
| `data/Partitions/browser/` | Chromium 管理的网站登录状态、网站存储和缓存 |

Electron 在专用 Worker 中使用内置 `node:sqlite`，启用 WAL、FULL 同步提交和外键，只更新相关记录。普通界面状态不携带历史消息和任务：会话、任务列表每页 50 条，消息、轨迹每页 100 条，支持加载更多。启动任务时只加载目标会话的完整上下文。

历史对话以独立侧栏显示，支持按日期分组、全量标题搜索、置顶和菜单删除。置顶单独保存在 SQLite，重启后保留；数据库 v1 自动升级至 v2，不影响聊天内容。

首次启动在同一事务导入当前 `models.json`、`browser-v2.json`、`runs.json`、`tabs.json`。未完成的 JSON 检查点先在内存中校验合并，记录内容摘要、数据库完整性和外键通过后才提交。成功后核对源文件哈希并立即删除旧文件，不创建备份；删除中断后继续清理，不重复导入。数据无效、源文件变化或数据库版本不受支持时停止启动并保留源文件。不导入更早的内嵌格式或外部 AppData。

迁移后通过应用设置管理模型及凭据，编辑或重新创建 JSON 不再更新已初始化的数据库。迁移后的目录不要再使用旧版程序打开。

所有模型 API Key 和 MCP 凭据（包括内置 Figma 令牌、自定义 MCP 环境变量和 HTTP 请求头）均使用 Electron `safeStorage` 加密保存在本机 SQLite 中。打开编辑表单时自动显示完整明文，可查看、复制和修改；关闭或取消编辑会清空表单中的凭据。普通设置快照仅返回 `hasKey` / `hasSecrets`，编辑时由主窗口单独请求解密后的凭据，无需 AI 后端在线。Python 运行时请求真实凭据，不访问数据库。上一版明文存储的模型 Key 和 Figma 令牌会在启动时重新加密，凭据与存储版本通过同一事务更新；失败时停止加载并保留原数据。聊天和工具结果为本地明文，未提供整库加密。更换 Windows 用户后可能需要重新填写凭据。数据目录不进入安装包，测试使用隔离目录。

任务检查点在 SQLite 事务提交后确认。流式文字约每 500 毫秒批量保存，强制退出可能丢失未提交的尾部。启动时将未完成任务标记中断并补充未知工具结果，不重放网页写入操作。

## 技能与 MCP

**设置 → MCP 服务 → 本地文件** 是随应用内置的 Filesystem MCP，无需 API Key、外部 Node 或首次联网下载。默认停用，启用后 AI 可在单个工作目录中读取、搜索、创建、编辑和移动文件；每次操作沿用 MCP 授权提示，可选择仅此次或本次会话允许。默认目录为应用数据目录下的 `workspace`（项目开发环境是 `data/workspace`），通过“选择目录”更换，通过“打开目录”在资源管理器查看。更换目录会撤销此服务的会话授权；任务执行期间不能更换或停用服务。文件和配置均由 Electron 所在的本机管理，Python 不保存应用配置。

内置服务使用 `@modelcontextprotocol/server-filesystem` 2.4.1，构建时打包官方服务及依赖，安装产物资源位于 `resources/mcp/filesystem`。复用 Electron 自带 Node 运行独立 stdio 子进程，不使用 `npx`。第三方许可随资源中的 `THIRD-PARTY-NOTICES.txt` 分发，上游许可来源见 `scripts/mcp-licenses/filesystem-LICENSE`。服务通过命令行限制唯一允许目录，不向模型开放更改目录的工具。服务连接失败时检查目录是否存在并可访问，然后再次测试连接；应用退出或停用时关闭连接。

**本地文件（内置 Filesystem）**：打开 **设置 → MCP 服务**，在“本地文件”卡片启用。默认工作目录为应用数据目录下的 `workspace`，可通过“选择目录”更换，通过“打开目录”查看生成的文件。只允许访问一个指定目录，无需安装 Node 或配置 API Key；首次默认停用，重启保留目录及启停状态。工作目录设置存储在 Electron SQLite 中，Python 仅负责连接和调用 MCP。

首次文件工具调用沿用 MCP 授权提示，可拒绝、仅允许此次或允许当前会话。更换目录会撤销该服务的会话授权；有任务运行时需先停止任务。连接失败时检查目录是否仍存在，点击“测试连接”重试。内置服务通过停用管理，不能删除；原有自定义 MCP 不受影响。

官方 `@modelcontextprotocol/server-filesystem` 锁定为 2.4.1，构建时打包为独立资源，运行时不下载依赖，复用 Electron 自带的 Node 24。服务与依赖的许可说明随资源放在 `mcp/filesystem/THIRD-PARTY-NOTICES.txt`；构建脚本中的 `mcp-licenses/filesystem-LICENSE` 保留上游许可原文。本次未接入 Tavily。

### Figma 读稿与图片下载

在 **设置 → MCP 服务 → Figma** 填写自己的 Figma 个人访问令牌，再启用服务。请在 Figma 的账号安全设置中生成令牌并勾选 `file_content:read`。令牌在本机加密保存，打开“配置令牌”时显示完整明文，仅随 API 请求发给 `api.figma.com`。清除令牌会停用服务。[Figma 令牌说明](https://developers.figma.com/docs/rest-api/personal-access-tokens/)

**测试连接**检查本地 MCP 和工具发现。实际读取文件时验证 Figma 令牌和文件权限。内置服务适合个人和小范围试用，随应用打包，无需另装 Node。

把 Figma Design 画板链接粘贴到 AI 助手中，例如：

> 读取这个 Figma 画板：`https://www.figma.com/design/FILEKEY/运营大屏?node-id=12-34`。按画布尺寸、组件及相对坐标、样式和待确认项，给我一份拖拽搭建清单。把图表的数据源和交互规则列为待确认项。

「设置 → 技能」中的 **Figma 读稿** 是内置技能。默认可以直接对设计稿提问，也可以发送 `/figma <链接> [问题]`。省略链接时使用当前 Figma 设计标签页。文件链接缺少画板节点时会列出候选画板。读稿会在模型和工具调用限额内自动分页，需要缩小范围时可以复制局部图层的链接。

要导出图片，在 Figma 复制画板或图层的选中链接，粘贴到助手并说「把这个图层下载成 PNG」。授权后，图片按 1× 保存到 Windows 下载目录，可从 DV-AGENT 的下载列表打开或定位。

技能共用应用数据目录下的 `skills/`，通过统一的执行器加载 `SKILL.md`。内置 Figma 包位于 `skills/builtin/figma/`，含技能说明、注册描述和 MCP 服务脚本。内置服务运行应用随附的脚本，设置中的「查看」打开应用数据目录下的包副本。应用更新未修改的 `SKILL.md` 并保留本地修改。重启应用后加载内置技能的自动触发规则。

在 **设置 → 技能** 选择包含 `SKILL.md` 的目录，应用将技能和配套文件复制到 `skills/external/`。已导入的技能会在启动时迁移，原目录保留。点击「查看」会在资源管理器中打开当前使用的技能目录。Python 按需读取说明和目录内文本，每个文件不超过 100 KB，不执行技能脚本。

在聊天输入框开头输入 `/`，可选择内置技能或已启用的本地技能。选中后补充问题，再发送。

普通技能通过正文指导模型。需要先调用 MCP 的技能可在 `SKILL.md` 的 YAML 中声明 `workflow`。用服务 ID 或设置中唯一的服务名称填写 `server`，用工具原名填写 `tool`，可用 `args` 传固定参数。可选 `url` 声明参数名 `argument`，并按 `origins`、`path_prefixes` 筛选消息或当前标签页的链接。可选 `select` 根据 URL 的 `query` 参数选择另一个 `tool`。分页可用 `pagination.argument` 和 `pagination.next` 声明游标参数及返回字段。工作流执行沿用 MCP 授权，模型根据返回数据和技能正文作答。

在 **设置 → MCP 服务** 配置 stdio 命令或 Streamable HTTP URL。参数填 JSON 字符串数组，环境变量或请求头填 JSON 字符串对象。敏感字段留空保留，填写 `{}` 清空。Python 管理连接、发现、调用和关闭；Electron 显示页面及授权提示。不提供 OAuth 或旧 SSE 配置。

## 开发与验证

日常开发运行 `npm run dev`。首次自动编译并打开窗口，保存界面 HTML/CSS/JS 后自动刷新应用界面，保留未发送草稿和当前对话；修改 Electron TypeScript 后自动编译并正常重启窗口，恢复标签页；修改 Python 源码后只重启 AI 服务。任务执行期间更新会等待任务结束或手动停止，编译错误在终端显示，修复后自动重试。无需反复关闭窗口或重新执行启动命令。

开发模式沿用 `data/`，也可通过 `DV_AGENT_DATA_DIR` 指定隔离目录。运行前先正常退出使用同一目录的已有实例；关闭窗口或在终端按 Ctrl+C 即可停止开发模式。`npm start` 仍是构建后普通启动，安装包不启用开发监听。Python 依赖变更后仍需运行 `npm run backend:setup`。

```powershell
npm run dev                     # 监听源码，自动刷新或重启
npm test                        # Python、协议、任务、授权、MCP、数据恢复
npm run test:desktop             # 真实 Electron + Python + 网页工具
npm run test:images              # 真实剪贴板、多图、视觉请求、readImage 与图片恢复
npm run test:filesystem          # 内置文件服务界面、目录选择及重启恢复
npm run test:dev                 # 隔离副本验证自动更新、编译恢复和退出清理
npm run test:filesystem          # 隔离 Electron 验证内置文件服务及重启恢复
npm run backend:build            # 打包 Python 后端
npm run dist:win                 # 构建 Windows 安装包
node scripts/verify-packaged.mjs # 无系统 Python 路径的打包验证
```

Python 核心在 `packages/ai/dv_agent`，依赖锁定在 `packages/ai/requirements.lock`；Electron 在 `src/desktop`，界面在 `src/ui`。产物在 `build/`、`dist/` 和 `release/`。

后续智能体和工作流可实现统一 Executor 接口，共用 TaskRuntime、ToolRegistry、runId、取消和任务记录；当前只内置 Agent 执行器。见 [架构与协议](docs/python-backend.md) 和 [验证记录](VERIFICATION.md)。

关闭应用及后端后，运行 `.\scripts\cleanup.ps1` 预览清理，增加 `-Apply` 执行。它清理构建中间产物、测试输出、旧备份、旧 designer 分区及明确的浏览器缓存；保留最新安装包、完整免安装目录、当前聊天及登录数据。执行前后比较受保护文件的 SHA-256，拒绝链接目录和未完成的提交。开发依赖环境保留。

网页工具面向常见 DOM 页面，不提供 Canvas 内容识别、复杂跨域 iframe 或 Chrome 扩展；浏览器常规下载保存至系统「下载」目录并可通过工具栏下载面板管理。

## 浏览器截图

内置 `browser_screenshot({ fullPage?: boolean })` 截取当前任务绑定的网页，默认可见区域，`fullPage: true` 截取当前已加载的整页。PNG 保存到应用数据目录的 `screenshots/`，工具返回路径、URL、像素尺寸和范围，并通过现有图片通道交给支持视觉的模型。图片 Base64 不写入对话或轨迹；后续回合需要再次看图时可重新截图。

截图沿用网页来源授权。整页截图不改变窗口大小或滚动位置，不自动触发懒加载，也不展开独立滚动容器。整页截图需要目标标签页可见且窗口未最小化；隐藏时会提示先切换标签页。开发者工具或调试连接被占用时，关闭后再试。最大边长 32767 像素、总像素 3200 万、PNG 10 MiB，超限请改用可见区域。截图结果提供本地路径，第一版不增加聊天图片预览或下载入口。

运行 `npm run test:screenshot` 可使用隔离数据目录验证真实 Electron 的可见区域尺寸、整页底部像素、滚动位置及调试连接清理。

## AI 回答用时

任务进度面板分别统计模型请求、工具执行和系统技能预加载。新请求记录显示输入文本估算 tokens（含工具定义，不含图片）、图片张数及响应发出的工具名称和数量；旧记录缺少这些字段时不补算。任务笔记按需保存长任务进度，完成后无需额外写笔记。模型可在一次响应中发出多个独立调用，运行时仍顺序执行，逐项检查授权、取消和预算；业务步骤与验证要求由技能提供。

回答过程中每秒显示整轮用时，包含模型和工具执行，等待授权时暂停；完成后在回答下方保留最终用时。停止、失败及中断会显示对应状态，历史回答重启后保留结果。旧消息没有计时数据时不补算。计时使用单调时钟，元数据不发送给模型；异常中断以最后保存的值为准，不计离线时间。

运行 `npm run test:timing` 可在隔离数据目录验证实时更新、授权暂停、连续回答、正文与滚动位置保持，以及历史重新加载。

## 手动压缩上下文

上下文不会自动生成摘要、裁剪旧工具结果或丢弃旧轮次。点击输入区上下文用量旁的“压缩上下文”，或发送 `/compact`，可在任务空闲时主动压缩。压缩调用当前选择的模型，保留最近交互和完整工具调用配对；原始消息、截图与工具记录不删除。已有摘要在后续回答中继续使用，重启后仍有效。

压缩期间禁止启动其他任务；失败时原上下文保留。没有可压缩历史时会提示。超过配置的上下文上限后，任务会停止并提示手动压缩或新建对话，不会静默删减历史。专项界面验证：`npm run build` 后运行 `node scripts/run-smoke.mjs --compact`。


## 将图片传入网页

`browser_prepare_image` 是与业务系统无关的浏览器工具。先 `browser_read`，再传入 `source`：聊天图片使用 `{type:"attachment",id:"真实附件ID"}`，本地/Figma 下载图片使用 `{type:"file",path:"本地绝对路径"}`，网络图片使用 `{type:"url",url:"https://..."}`。附件由当前任务的聊天 ID 解析，模型无需知道内部文件位置。

工具成功返回 `value.data`，包含 `ref`、`filename`、`mimeType`、`size`。网页主世界中的 `window.__DV_AGENT_IMAGES__[ref]` 提供 `file: File` 和 `signal: AbortSignal`。技能可通过 `browser_eval` 将 File 交给目标系统自己的接口；工具本身不调用上传服务，不返回服务器资源路径，也不依赖 DataView SDK。使用结束后在 `finally` 中调用记录的 `controller.abort()` 并删除该引用。图片字节只在桌面和目标网页间传输，不进入模型参数或工具结果。

传输沿用来源与目标网页授权，支持 PNG、JPEG、GIF、WebP、SVG，单张最多 128 MiB；聊天附件仍受聊天自身的格式与 20 MiB 限制。引用仅在当前任务与页面中有效，取消、任务结束、切换标签、导航和网页脚本执行失败时清理。此工具替代原来的 `browser_upload_image`，旧技能需更新调用流程。

导入技能时再次选择同一来源目录，会更新技能副本和说明，保留原技能 ID 和启用状态；源码目录修改不会自动同步。工具定义变化后需重启 DV-agent，并使用新任务加载最新工具与技能。
