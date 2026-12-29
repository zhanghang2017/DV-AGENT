---
name: Figma 读稿
description: 读取设计稿的画板、图层和样式，导出节点预览与 PNG 素材。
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

提供 Figma Design 链接和需要了解的内容。使用 FIGMA_ACCESS_TOKEN 配置访问令牌。链接中的 node-id 可直接定位节点。

使用支持标准 MCP stdio 的客户端启动同目录的 `node server.mjs`，在服务进程的环境变量中设置令牌。

## 可用工具

- `figma_list_frames` 列出候选画板。链接指向局部节点时，结合 `parentFrame` 与 `positionHint` 理解它在画板中的位置。
- `figma_outline` 读取层级，支持按名称或文字 `query`、坐标范围 `region` 筛选。首页的 `chunks` 是按阅读顺序排列的候选分区。
- `figma_read_frame` 读取布局、文字与样式。可用 `withPreview: true` 同时读取预览。分页时保持链接和节点一致，将 `nextCursor` 传给下一页的 `cursor`。查看 `unsupportedCss` 了解未转换属性。
- `figma_render_preview` 获取节点预览，辅助确认层叠关系与边界。已有对应预览时可以复用。
- `figma_download_image` 返回 PNG 临时下载链接。传入单个 `nodeId` 或最多 12 个 `nodeIds`，由客户端选择保存方式。

## 依据任务范围使用设计数据

查稿时回答用户关心的设计问题，说明实际读取范围和仍有疑问的内容。局部实现聚焦指定节点。整页实现可以参考候选分区，并检查各区之间的间距和整体布局。

用户需要核验时，依据约定的范围和标准检查布局、文字、样式与交互。如果能访问运行页面，可将对应区域与设计预览对照。说明观察到的差异和缺少条件而无法核实的部分。
