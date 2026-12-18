import { parse } from 'acorn';

export type EvalFormat = 'auto' | 'expression' | 'body' | 'function';
export interface ParsedScript { source: string; format: Exclude<EvalFormat, 'auto'>; ast: any }

export function parseBrowserScript(source: string, format: EvalFormat = 'auto'): ParsedScript {
  const options = { ecmaVersion: 'latest' as const };
  const expression = () => parse(`async function __eval__(){return (\n${source}\n);}`, options) as any;
  try {
    if (format === 'function') {
      let ast: any;
      try {
        ast = expression();
      } catch (error) {
        throw new Error(`${(error as Error).message}（format="function" 需要函数表达式，如 async ({args, el, refs}) => { ... }；若直接编写多行语句与 return，请改用 format="body" 或省略 format）`);
      }
      const value = ast.body[0].body.body[0].argument;
      if (!['ArrowFunctionExpression', 'FunctionExpression'].includes(value.type) || value.generator) {
        throw new Error('format="function" 需要普通函数或异步函数表达式（如 async ({args, el, refs}) => { ... }）；若直接编写语句，请改用 format="body" 或省略 format');
      }
      return { source, format, ast };
    }
    if (format === 'expression') return { source, format, ast: expression() };
    if (format === 'auto') {
      const asAutoExpression = (exprSource: string, ast: any): ParsedScript => {
        const value = ast.body[0].body.body[0].argument;
        if (['ArrowFunctionExpression', 'FunctionExpression'].includes(value?.type) && !value.generator) {
          return { source: exprSource, format: 'function', ast };
        }
        return { source: exprSource, format: 'expression', ast };
      };
      try { return asAutoExpression(source, expression()); } catch { /* Accept an expression followed by a semicolon/comments too. */ }
      try {
        const program=parse(source,{...options,allowAwaitOutsideFunction:true}) as any;
        if(program.body.length===1&&program.body[0].type==='ExpressionStatement'){
          const node=program.body[0].expression;
          const sliced = source.slice(node.start, node.end);
          return asAutoExpression(sliced, parse(`async function __eval__(){return (\n${sliced}\n);}`, options) as any);
        }
      }catch{/* Try stripping a trailing semicolon/comment on an anonymous function expression, then fall back to statement body. */}
      const stripped = source.replace(/;\s*(?:\/\/[^\n]*|\/\*[\s\S]*?\*\/|\s)*$/, '').trim();
      if (stripped && stripped !== source) {
        try {
          return asAutoExpression(stripped, parse(`async function __eval__(){return (\n${stripped}\n);}`, options) as any);
        } catch { /* Fall back to statement body. */ }
      }
    }
    return { source, format: 'body', ast: parse(`async function __eval__(){\n${source}\n}`, options) };
  } catch (error) {
    throw Object.assign(new Error(`JavaScript SyntaxError: ${(error as Error).message}`), { code: 'EVAL_SYNTAX', executionStarted: false });
  }
}

const readMethods = new Set(['querySelector', 'querySelectorAll', 'getElementById', 'getElementsByTagName', 'getElementsByClassName', 'getAttribute', 'hasAttribute', 'matches', 'closest', 'getBoundingClientRect', 'getClientRects', 'includes', 'startsWith', 'endsWith', 'slice', 'substring', 'trim', 'trimStart', 'trimEnd', 'toLowerCase', 'toUpperCase', 'split', 'join', 'indexOf', 'lastIndexOf', 'at', 'charAt', 'map', 'filter', 'find', 'findIndex', 'some', 'every', 'reduce', 'flat', 'flatMap', 'concat']);
const readFunctions = new Set(['getComputedStyle', 'Number', 'String', 'Boolean', 'parseInt', 'parseFloat', 'isFinite', 'isNaN']);
const highRiskWrites = new Set(['fetch', 'XMLHttpRequest', 'sendBeacon', 'WebSocket', 'EventSource', 'RTCPeerConnection', 'submit', 'requestSubmit', 'open', 'assign', 'replace', 'setItem', 'removeItem', 'clear', 'write', 'writeln']);
const pageWrites = new Set(['click', 'dispatchEvent', 'close', 'reload', 'pushState', 'replaceState', 'setAttribute', 'removeAttribute', 'append', 'appendChild', 'prepend', 'remove', 'replaceChild', 'insertBefore', 'focus', 'blur', 'scrollTo', 'scrollBy', 'scrollIntoView']);

function isCookieWriteTarget(node: any): boolean {
  return node?.type === 'MemberExpression'
    && !node.computed
    && node.property?.name === 'cookie'
    && node.object?.type === 'Identifier'
    && node.object?.name === 'document';
}

function isKnownSafeStaticCall(callee: any, name: string | undefined): boolean {
  if (callee?.type !== 'MemberExpression' || callee.computed || callee.object?.type !== 'Identifier' || !name) return false;
  const obj = callee.object.name;
  if (obj === 'Array') return name === 'from' || name === 'isArray';
  if (obj === 'Object') return name === 'keys' || name === 'values' || name === 'entries';
  if (obj === 'JSON') return name === 'stringify' || name === 'parse';
  if (obj === 'Math') return name !== 'random';
  if (obj === 'console') return ['log', 'warn', 'error', 'info', 'debug'].includes(name);
  return false;
}

/** Conservative authorization hints, never a sandbox or a proof about page-owned getters. */
export function classifyBrowserEvalScript(script: ParsedScript | string): { classification: 'readonly' | 'side_effect' | 'unknown'; readOnly: boolean; highRisk: boolean; reasons: string[] } {
  let parsed: ParsedScript;
  try { parsed = typeof script === 'string' ? parseBrowserScript(script) : script; }
  catch { return { classification: 'unknown', readOnly: false, highRisk: false, reasons: ['无法解析 JavaScript'] }; }
  const reasons = new Set<string>();
  let sideEffect = false;
  let highRisk = false;
  const unknown = (why: string) => reasons.add(why);
  const write = (why: string, isHighRisk = false) => { sideEffect = true; if (isHighRisk) highRisk = true; reasons.add(why); };
  function visit(node: any): void {
    if (!node || typeof node !== 'object') return;
    if (node.type === 'AssignmentExpression' || node.type === 'UpdateExpression' || node.type === 'UnaryExpression' && node.operator === 'delete') {
      const target = node.left ?? node.argument;
      if (isCookieWriteTarget(target)) write('写入或修改 Cookie', true);
      else if (target?.type === 'MemberExpression') write('修改对象或页面状态');
      else unknown('变量赋值需要确认');
    }
    if (node.type === 'ImportExpression') { highRisk = true; unknown('动态模块加载需要二次确认'); }
    if (node.type === 'NewExpression' || node.type === 'TaggedTemplateExpression' || node.type === 'WithStatement') unknown('动态或构造执行');
    if (node.type === 'Property' && (node.kind !== 'init' || node.method)) unknown('访问器或对象方法');
    if (node.type === 'MemberExpression' && node.computed && node.property.type !== 'Literal') unknown('动态属性访问');
    if (node.type === 'CallExpression' || node.type === 'NewExpression') {
      const callee = node.callee;
      const name = callee?.type === 'Identifier' ? callee.name : callee?.type === 'MemberExpression' && !callee.computed ? callee.property.name : undefined;
      if (name && highRiskWrites.has(name)) write(`可能产生高危外发请求、提交或持久化写入: ${name}`, true);
      else if (name && pageWrites.has(name)) write(`可能产生页面交互或 DOM 变更: ${name}`);
      else if (name === 'eval' || name === 'Function') { highRisk = true; unknown(`动态代码执行需要二次确认: ${name}`); }
      else if (callee?.computed) unknown('计算属性调用');
      else if (callee?.type === 'Identifier' && readFunctions.has(name)) { /* Known helper. */ }
      else if (isKnownSafeStaticCall(callee, name)) { /* Known pure static helper. */ }
      else if (callee?.type === 'MemberExpression' && readMethods.has(name)) { /* Known extraction helper. */ }
      else unknown(`无法确认函数副作用: ${name ?? '匿名/动态调用'}`);
    }
    for (const [key, value] of Object.entries(node)) {
      if (key === 'start' || key === 'end') continue;
      if (Array.isArray(value)) value.forEach(visit);
      else if (value && typeof value === 'object') visit(value);
    }
  }
  visit(parsed.ast);
  const classification = sideEffect ? 'side_effect' : reasons.size ? 'unknown' : 'readonly';
  return { classification, readOnly: classification === 'readonly', highRisk, reasons: [...reasons] };
}
