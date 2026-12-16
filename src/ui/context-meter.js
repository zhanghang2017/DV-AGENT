export const DEFAULT_CONTEXT_WINDOW = 131072;
const CONTEXT_RING_C = 43.9823;
export const formatTokens = (n) => (n >= 1024 && n % 1024 === 0 ? `${n / 1024}K` : n >= 1000 ? `${(n / 1000).toFixed(1).replace(/\.0$/, '')}K` : String(n));

export function formatDayLabel(ts) {
  const date = new Date(ts || 0);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const yesterday = new Date(today);
  yesterday.setDate(yesterday.getDate() - 1);
  if (date >= today) return '今天';
  if (date >= yesterday) return '昨天';
  return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日`;
}

export function estimateTextTokens(text) {
  if (!text) return 0;
  let nonAscii = 0;
  for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) > 127) nonAscii++;
  return Math.ceil(nonAscii * 1.5 + (text.length - nonAscii) / 3.5);
}

export function estimateChatTokens(chat) {
  if (!chat) return 0;
  if (typeof chat.context?.tokens === 'number') return chat.context.tokens;
  const upto = Number.isInteger(chat.compact?.upto) ? chat.compact.upto : 0;
  let total = chat.compact?.summary ? estimateTextTokens(chat.compact.summary) + 8 : 0;
  for (const m of chat.messages?.items ?? []) {
    if (typeof m._position === 'number' && m._position < upto) continue;
    total += 8 + estimateTextTokens(typeof m.content === 'string' ? m.content : '');
    if (m.tool_calls) total += estimateTextTokens(JSON.stringify(m.tool_calls));
  }
  return total;
}

export function createContextMeter({ $, getState, getCurrentChat, getModelChoice, getChatId, runningChat, call, refresh, renderComposer, toast }) {
  let compacting = false;

  function contextUsage() {
    const state = getState();
    const currentChat = getCurrentChat();
    const model = state?.settings?.models?.find((m) => m.id === getModelChoice());
    const limit = model?.contextWindow || DEFAULT_CONTEXT_WINDOW;
    const used = estimateChatTokens(currentChat);
    const ratio = Math.min(1, Math.max(0, used / limit));
    const pct = Math.round(ratio * 100);
    return { used, limit, ratio, pct };
  }

  function render() {
    const currentChat = getCurrentChat();
    const { used, limit, ratio, pct } = contextUsage();
    $('context-ring-fill').style.strokeDashoffset = (CONTEXT_RING_C * (1 - ratio)).toFixed(2);
    $('context-percent').textContent = `${pct}%`;
    $('context-meter').dataset.level = pct >= 85 ? 'high' : pct >= 65 ? 'warn' : 'ok';
    $('context-meter').title = `上下文约 ${formatTokens(used)} / ${formatTokens(limit)} tokens (${pct}%)${currentChat?.context?.compacted || currentChat?.compact?.summary ? ' · 已压缩' : ''} · 发送 /compact 可压缩`;
  }

  async function compact() {
    if (compacting || runningChat()) {
      const msg = '请等待当前任务结束后再压缩';
      toast(msg);
      throw new Error(msg);
    }
    const chatId = getChatId();
    if (!chatId) {
      const msg = '没有可压缩的对话';
      toast(msg);
      throw new Error(msg);
    }
    compacting = true;
    renderComposer();
    try {
      await call('chat.compact', { chatId, modelId: getModelChoice() });
      await refresh();
      toast('上下文已压缩，原始聊天记录已保留');
    } finally {
      compacting = false;
      renderComposer();
    }
  }

  return {
    render,
    compact,
    getUsage: contextUsage,
    isCompacting: () => compacting,
  };
}
