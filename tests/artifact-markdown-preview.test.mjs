import test from 'node:test';
import assert from 'node:assert/strict';
import {renderMarkdownPreviewHTML} from '../dist/desktop/artifact-preview.js';

const body=raw=>renderMarkdownPreviewHTML('报告.md',raw).split('<article>')[1].split('</article>')[0];

test('Markdown preview renders report tables, alignment and complete block syntax',()=>{
  const html=body('\uFEFF# 报告\r\n\r\n来源：统计局\r\n日期：2026年\r\n\r\n| 维度 | 读数 | 期间 | 说明 |\r\n|:---|---:|:---:|---|\r\n| GDP | **4.5%** | 2026Q3 | 增长 |\r\n\r\n---\r\n\r\n1. 证据\r\n   - 嵌套 *重点*\r\n2. 结论\r\n\r\n> 引用\r\n> 第二行\r\n\r\n~~删除~~\r\n\r\n- [x] 完成\r\n- [ ] 待办\r\n\r\n```html\r\n<script>alert(1)</script>\r\n```');
  assert.match(html,/<h1>报告<\/h1>/);
  assert.match(html,/来源：统计局<br\s*\/>\s*日期：2026年/);
  assert.match(html,/<table>/);
  assert.equal((html.match(/<th[ >]/g)||[]).length,4);
  assert.match(html,/<th align="right">读数<\/th>/);
  assert.match(html,/<td align="center">2026Q3<\/td>/);
  assert.match(html,/<strong>4.5%<\/strong>/);
  assert.match(html,/<hr\s*\/>/);
  assert.match(html,/<ol>[\s\S]*<ul>[\s\S]*<em>重点<\/em>[\s\S]*<\/ol>/);
  assert.match(html,/<blockquote>[\s\S]*第二行/);
  assert.match(html,/<del>删除<\/del>/);
  assert.match(html,/aria-label="已完成">☑/);
  assert.match(html,/aria-label="未完成">☐/);
  assert.match(html,/<pre><code>&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.doesNotMatch(html,/<script|<input/);
});

test('Markdown preview preserves safe HTML layout and filters active content and CSS',()=>{
  const html=body(`<div id="section" style="text-align:center;font-weight:700;font-style:italic;text-decoration:underline;color:red;position:fixed;background:url(https://evil.test/pixel)" onclick="attack()">
<details open><summary>摘要</summary><span>内容</span></details>
<table><caption>数据</caption><thead><tr><th scope="col" colspan="2">指标</th></tr></thead><tbody><tr><td rowspan="2" align="right">4.5%</td><td>GDP</td></tr></tbody></table>
<script>attack()</script><style>body{display:none}</style><iframe src="https://evil.test"></iframe>
<form action="https://evil.test"><input autofocus onfocus="attack()"><button>提交</button></form>
<svg onload="attack()"><a href="javascript:attack()">svg</a></svg>
<img src="https://evil.test/pixel" onerror="attack()"><object data="https://evil.test"></object>
</div>`);
  assert.match(html,/<div id="section" style="text-align:center;font-weight:700;font-style:italic;text-decoration:underline">/);
  assert.match(html,/<details open><summary>摘要<\/summary>/);
  assert.match(html,/<th scope="col" colspan="2">指标<\/th>/);
  assert.match(html,/<td rowspan="2" align="right">4.5%<\/td>/);
  assert.doesNotMatch(html,/<(?:script|style|iframe|form|input|button|svg|img|object)\b|\son\w+=|position:|background:|color:|attack\(\)/);
});

test('Markdown preview allows only HTTP(S) and fragment links, including encoded attacks',()=>{
  const html=body(`<a href="https://example.com" target="opener" rel="opener">安全</a>
<a href="http://example.com">HTTP</a><a href="#section">段落</a>
<a href="javascript:alert(1)">JS</a><a href="jav&#x61;script:alert(1)">实体</a>
<a href="java&#10;script:alert(1)">换行</a><a href="data:text/html,bad">Data</a>
<a href="file:///secret">文件</a><a href="artifact://chat/other/secret">产物</a>
<a href="//evil.test">协议相对</a><a href="../other.md">相对</a>
<a href="https://[">无效</a>

[恶意](javascript:alert%281%29)

![替代文字](https://evil.test/pixel)`);
  assert.match(html,/<a href="https:\/\/example.com" target="_blank" rel="noopener noreferrer">安全<\/a>/);
  assert.match(html,/<a href="#section">段落<\/a>/);
  assert.equal((html.match(/href=/g)||[]).length,3);
  assert.doesNotMatch(html,/<img|rel="opener"|target="opener"/);
  assert.match(html,/替代文字/);
});

test('Markdown preview escapes names and preserves truncated and unfinished documents',()=>{
  const html=renderMarkdownPreviewHTML('<script>文件</script>.md','# 报告\n\n```\n未结束 <b>代码',true);
  assert.match(html,/<title>&lt;script&gt;文件&lt;\/script&gt;.md<\/title>/);
  assert.match(html,/文件超过 1 MiB/);
  assert.match(html,/<pre><code>未结束 &lt;b&gt;代码\n<\/code><\/pre>/);
  assert.match(html,/Content-Security-Policy/);
  assert.match(html,/script-src 'none'/);
  assert.match(html,/base-uri 'none'/);
  assert.doesNotThrow(()=>body(''));
  assert.match(body('| A | B |\n|---|---|\n| 数据'),/<table>/);
});
