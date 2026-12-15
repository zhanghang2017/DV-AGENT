---
name: Figma 读稿
description: 读取设计稿的画板、图层和样式，生成拖拽搭建清单。
command: /figma
triggers:
  question: '读取|读一下|查看|看看|看一下|分析|总结|列出|提取|整理|检查|介绍|讲讲|解读|有哪|有什么|是什么|什么颜色|多大|多少|怎么|如何|哪些|给我|吗[？?\s]*$|\bread\b|\blist\b|\banaly[sz]e\b|\bsummari[sz]e\b|\bwhat\b|\bwhich\b|\bhow\b'
  subject: '设计稿|设计图|design (?:file|mockup)|读取\s*figma|read\s+(?:this\s+)?figma'
  detail: '大屏|画板|图层|组件|按钮|样式|颜色|字号|字体|圆角|描边|阴影|填充|文字|布局|尺寸|间距|坐标|设计稿内容|frame|layer|component|button|styles?|colors?|fonts?|spacing|layout'
  current_tab: '^(?:(?:请|帮我)\s*)?(?:读一下|读取|总结|分析|看看)(?:这个|当前)?(?:页面|设计)?[。！!\s]*$'
  exclude: '^(?:(?:请|帮我|能否|可以|直接)\s*)*(?:打开|访问|跳转|登录|下载|导出|编辑|修改|删除|更新|open\b|visit\b|download\b|export\b)|(?:在|用)浏览器(?:中)?(?:打开|访问)|(?:不要|不用|别)\s*(?:读取|调用|使用)\s*(?:Figma|设计稿|读稿技能)|缩略图|预览|\bpreview\b'
workflow:
  server: builtin-figma
  tool: figma_list_frames
  url:
    argument: url
    origins: [https://www.figma.com, https://figma.com]
    path_prefixes: [/design/, /file/]
    missing: 请粘贴 Figma 设计链接，或打开设计稿后再发送
  select:
    query: node-id
    tool: figma_outline
    args: {depth: 6}
    max_pages: 3
  detail:
    tool: figma_read_frame
    intent: '图层|样式|颜色|字号|字体|圆角|描边|阴影|填充|文字|\blayers?\b|\bstyles?\b|\bcolors?\b|\bfonts?\b'
    node_id: '(?:节点(?:\s*ID)?|node[- ]?id)\s*[:：=#]?\s*(?P<id>\d+[-:]\d+)(?![\d:-])'
    linked_node: '^(?:(?:请|帮我|能否|可以|直接|读取|读一下|查看|看看|列出|告诉我|提取|分析|获取)\s*)*(?:这个|该|所选|选中(?:的)?|链接中(?:的)?|链接指向(?:的)?)\s*(?:模块|节点|组件|图层)\s*(?:的|有哪些|有什么)?\s*(?:内部|详细)?\s*(?:图层|样式|颜色|字号|字体|圆角|描边|阴影|填充|文字)'
    exclude_names: '(?:(?:这张|整个|这个|该|当前)\s*)?(?:画板|大屏|设计稿|设计图|页面|全部模块|所有模块|dashboard|frame|screen|page|design)'
    names:
      - '(?:^|[，。！？；:：])\s*(?:(?:请|帮我|能否|可以|直接|想知道|想看|读取|读一下|查看|看看|列出|告诉我|提取|分析|获取)\s*)*(?P<name>[^，。！？；:：]{1,80}?)\s*(?:模块\s*)?(?:的|有哪些|有什么)\s*(?:内部|详细)?\s*(?:图层|样式|颜色|字号|字体|圆角|描边|阴影|填充|文字)'
      - '\b(?:layers?|styles?|colors?|fonts?)\s+(?:of|for)\s+(?P<name>[^,.!?;:]{1,80})\s*[.!?]?\s*$'
    node_argument: nodeId
    items: items
    root: frame
    name: name
    id: id
  pagination:
    argument: cursor
    next: nextCursor
    truncated: truncated
---

# Figma 读稿

把 Figma 设计链接贴到对话里，直接问「这个设计稿有哪些组件？」。也可以发送 `/figma <链接> [问题]`。消息里的设计链接优先，省略链接时可以使用当前 Figma 设计标签页。

## 工具

- `figma_outline` 以紧凑树形大纲读取画板或模块层级（默认 `depth=6`，支持 `query` 关键字搜索与 `region` 区域过滤），首页还会返回顶层业务分片 `chunks`（按阅读顺序排列），用于拆分区块并定位目标 `nodeId`。
- `figma_render_preview` 导出画板或节点缩略图，供视觉识别跨图层叠放的业务模块边界（建议与 `figma_outline` 配合做“视觉 + 坐标”双校验）。
- `figma_read_frame` 仅在锁定具体局部模块 `nodeId` 后用于精读详细样式与属性：
  - 传入 `withPreview: true` 可在首页同时获取局部缩略图（双模态对照，分页游标续读时不重复附图）；
  - 返回已预处理 `style.css`（渐变、阴影、模糊、Flex/overflow），无法精确转译的复杂属性会保留原始字段并在 `unsupportedCss` 中标出；
  - 遇到 `vectorClusterHints` 提示密集矢量碎片时，可保留原节点或按提示合并导出为切图；已导出局部预览图时勿重复调用 `figma_render_preview`。
- `figma_list_frames` 列出文件中的候选画板。向用户提供名称、所在页面和对应的斜杠命令，等待用户选择。

## 回答

根据本轮读取到的设计数据用中文回答用户的问题。用户没有指定问题时，按画板尺寸、组件及相对坐标、主要样式和待确认项给出拖拽搭建清单。无法确认的内容要明确指出。如果只读到了部分图层，请说明读取范围。

## 还原验收与收尾

- **分区分步 + 真实预览验收**：先按 `chunks` 拆分区块并逐区实现（尽量为区块容器保留稳定标识/选择器）；在**真实运行/预览页**上优先使用 `selector` 调用 `browser_visual_compare` 生成对比证据，并通过 `verification_submit` 绑定 `zoneId` 与 `compareTraceId` 提交分区验收，最后对整页（`zoneId="__full_page__"`）完成终验。若无法确认当前处于真实预览态，应如实标注未验收，不得在占位态上盲调。
- **默认标准还原模式**：当主要布局结构、数据、配色、字体与坐标轴等核心要素已与设计稿一致时，即视为达标并直接总结结束；禁止围绕 1–3px 的柱宽、间距或边距差异反复执行 `browser_eval` 微调循环。
- **精细微调模式**：仅当用户明确要求「微调 / 精细化 / 像素级对齐」时，才允许针对局部几何细节做最多 3 轮微调，随后收敛收尾。
- **禁止重复导图**：同一节点已通过 `figma_read_frame(withPreview=true)` 或 `figma_render_preview` 获取预览图后，不要对同一节点重复导图。
