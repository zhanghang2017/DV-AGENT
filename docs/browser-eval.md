# 页面脚本执行

`browser_eval` 在任务控制页的主世界执行 JavaScript，并等待异步结果。它提供页面求值能力，不是 JavaScript 沙箱，也不提供完整 CDP、持久化 REPL 或 Service Worker 控制。

## 调用契约

旧调用 `{ "script": "document.title" }` 保持可用。`auto` 默认先按表达式解析（顶层普通或异步函数表达式会自动识别为 `function` 并以 `({ args, el, refs })` 调用，对标 Playwright `page.evaluate`），否则按异步函数体解析；函数体需要显式 `return`。若需返回函数对象本身，需显式传 `format: "expression"`。

推荐使用显式函数与结构化参数：

```json
{
  "script": "({ args, el }) => ({ title: el.textContent, limit: args.limit })",
  "format": "function",
  "args": { "limit": 10 },
  "ref": "最近一次 browser_read 返回的 ref",
  "timeoutMs": 10000
}
```

- `format` 支持 `auto`、`expression`、`body`、`function`。表达式和函数体可直接使用 `args`、`el`、`refs`、`files`。
- `ref` 与 `refs` 互斥。前者绑定到 `el`；后者是名称到引用的映射，通过 `refs.名称` 使用，最多 20 个。
- `files` 为可选的命名文件映射（1～20 项），值支持本地绝对路径字符串、`{ type: "file", path }` 或 `{ type: "attachment", id }`。单文件上限 32 MiB，单次合计上限 64 MiB。宿主在执行前完成路径/附件校验与授权（本地文件按 `file:<realPath>` 关键确认），并在同一 CDP `objectGroup` 内分块构造标准主世界 `File` 对象，仅以只读局部变量 `files` 注入脚本闭包，不触碰 DOM 或 `window` 全局命名空间，调用结束自动释放句柄。
- `args` 为 JSON 对象，最大 64 KiB；`script` 最多 20000 字符。
- `tabId` 默认当前任务目标，也可指定本任务控制的其他标签页；执行不会切换任务目标或前台焦点。
- `frameId` 使用 `browser_read.frames` 返回的标识。有引用时自动推导目标 frame，无引用时默认主 frame。
- 引用必须来自同一目标文档。跨 frame 混传、引用与显式 frame 不匹配、节点断开或文档替换均在执行前拒绝；不会根据标签或文本重新定位元素。
- `timeoutMs` 为 500～30000 毫秒的整数，默认 10000。执行后的结果提取使用剩余预算；连接发现和资源清理各自有界，不属于用户脚本执行时间。

## 权限与隔离

`approval` 使用站点授权，可单次或本会话授权。`full_access` 免除常规授权；静态分析发现副作用或无法确认函数行为时，仍逐次关键确认。跨源 iframe 还需要对应 origin 的授权。

AST 分析只提供可解释的授权提示，不能证明任意页面函数、getter、Proxy 或被页面替换的内建方法没有副作用。脚本始终按潜在副作用工具管理，不向只读 worker、只读执行模式或受限验证节点开放。

共享只读标签页与人工接管保护页不允许任意脚本执行。完整访问模式不扩大标签页控制权。使用脚本不能绕过人工接管后的重新读取核验机制。

## 执行与返回

CDP 连接按 WebContents 串行使用，只释放本服务取得的连接。用户 DevTools 或其他调试客户端占用连接时返回 `CDP_BUSY`，不抢占，也不降级重跑。页面读取使用 CDP frame 适配器；Electron `WebFrameMain` 自身没有 isolated-world 执行方法。

引用通过隔离世界中的文档令牌定位到主世界。跨进程 iframe 使用独立 CDP session；DOM 快照引用经 backend node 转换后才传入主世界。执行前及返回时均核对文档身份，调用结束释放对象句柄与监听器。

成功结果保留 `value`，并增加 `executionId`、`tabId`、`frameId`、`durationMs`、`executionState`。返回 `undefined` 时 `value` 为 `null`，另带 `undefinedResult` 和说明。

结果在宿主进程遍历 CDP 属性描述符，不主动调用 getter 或 `toJSON`。循环引用标为 `[Circular]`，访问器标为 `[Getter]`；BigInt 使用带 `n` 后缀的字符串，日期使用 ISO 字符串，Map/Set 展开 inspector entries，DOM 节点返回简短描述。限制深度 8、节点 500、单对象属性 100、单字符串 4000 字符及总输出 64 KiB；截断时返回 `truncated: true`。

最多附带 20 条、合计约 12 KiB 的控制台日志。日志属于目标上下文的执行窗口，可能包含页面自身活动，不能保证只来自本次脚本。页面异常保留有界错误名称和堆栈。结果、日志和异常内容均按不可信网页内容处理。

## 中断语义

错误通过既有错误通道返回，附带 `executionStarted` 等元数据。执行前校验、拒绝授权与失效引用不会登记为结果未知的写入；已开始执行的超时、断连或异常进入既有不确定操作核验流程。

超时或取消会尝试终止执行，但不能撤销已生效的 DOM 修改、提交或网络请求，也不能保证清除脚本创建的计时器等异步活动。未确认结束的求值会阻止该页面后续脚本，直到原求值结束或所属文档被替换。任何已开始执行的脚本都不会自动重试或换引擎重跑。

## 验证

```text
npm run build
npm run backend:test
node --test tests/script-safety.test.mjs tests/browser-eval.test.mjs tests/host.test.mjs tests/browser-tools-phase1.test.mjs tests/browser-tools-phase2b.test.mjs tests/web-search-and-ax.test.mjs tests/phase4b-tabs-and-extract.test.mjs tests/web-and-tab-isolation.test.mjs
node scripts/run-smoke.mjs --eval
```

真实 Electron smoke 使用独立临时 profile 和本地页面，验证严格 CSP、Shadow DOM、iframe 引用、诊断、超时和连接占用，不依赖 Mock 推断执行引擎行为。
