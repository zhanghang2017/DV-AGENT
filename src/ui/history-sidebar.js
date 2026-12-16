import { escapeHTML as esc } from './html.js';
import { icon } from './icons.js';
import { formatDayLabel } from './context-meter.js';

export function createHistorySidebar({ $, getState, getChatId, showChat, call, refresh, toast, isAiFloat, onBeforeOpen, onSelectChat }) {
  let chatItems = [];
  let historyCursor = null;
  let historyExpanded = false;
  let historyQuery = '';
  let historyRevision = 0;
  let historyRequest = 0;
  let historyTimer;
  let historyMenu = '';
  let historyLoading = false;
  let historyLoadingMode = '';
  let lastHistoryHTML = '';
  let historyBatchMode = false;
  const historySelected = new Set();
  let historyDeletePending = false;
  const pinIcon = icon('pin');

  function historyGroup(chat) {
    return chat.pinned ? '置顶' : formatDayLabel(chat.updated);
  }

  function render() {
    const state = getState();
    const chatId = getChatId();
    const sorted = [...chatItems].sort((a, b) => Number(b.pinned) - Number(a.pinned) || (b.updated ?? 0) - (a.updated ?? 0) || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0));
    const activeRuns = state?.runs ?? (state?.running ? [state.running] : []);
    const runningIds = new Set(activeRuns.map((r) => r.chatId).filter(Boolean));
    const selectable = sorted.filter((c) => !runningIds.has(c.id));
    for (const id of [...historySelected]) if (!selectable.some((c) => c.id === id)) historySelected.delete(id);
    $('history-batch').hidden = historyBatchMode;
    $('history-batch').disabled = !sorted.length;
    $('history-batch-bar').hidden = !historyBatchMode;
    $('history-select-all').disabled = !selectable.length;
    $('history-select-all').checked = selectable.length > 0 && selectable.every((c) => historySelected.has(c.id));
    $('history-selected-count').textContent = `已选 ${historySelected.size} 项`;
    $('history-delete-selected').disabled = !historySelected.size;
    $('history-delete-all').disabled = (!sorted.length && !(historyBatchMode && historyQuery)) || historyLoading || runningIds.size > 0;
    $('history-delete-all').textContent = state?.incognito ? '清空此无痕窗口的历史对话' : '清空当前身份的历史对话';
    let group = '';
    let html =
      sorted
        .map((c) => {
          const next = historyGroup(c);
          const heading = next !== group ? `<h3 class="history-group">${esc(next)}</h3>` : '';
          group = next;
          const isRunning = runningIds.has(c.id);
          if (historyBatchMode) {
            const checked = historySelected.has(c.id);
            return `${heading}<div class="history-item ${checked ? 'selected' : ''}"><input class="history-check" type="checkbox" data-check-chat="${esc(c.id)}" ${checked ? 'checked' : ''} ${isRunning ? 'disabled title="请先停止任务"' : ''} aria-label="选择 ${esc(c.title)}"><button class="history-title" data-toggle-chat="${esc(c.id)}" title="${esc(c.title)}" ${isRunning ? 'disabled' : ''}>${esc(c.title)}</button></div>`;
          }
          return `${heading}<div class="history-item ${c.id === chatId ? 'selected' : ''} ${c.pinned ? 'pinned' : ''} ${historyMenu === c.id ? 'menu-open' : ''}"><button class="history-title" data-chat="${esc(c.id)}" title="${esc(c.title)}" ${c.id === chatId ? 'aria-current="true"' : ''}>${esc(c.title)}</button><div class="history-actions"><button data-pin-chat="${esc(c.id)}" data-pinned="${!c.pinned}" title="${c.pinned ? '取消置顶' : '置顶'}" aria-label="${c.pinned ? '取消置顶' : '置顶'}">${pinIcon}</button><button data-history-menu="${esc(c.id)}" aria-label="更多操作" aria-haspopup="menu" aria-expanded="${historyMenu === c.id}">${icon('more')}</button></div>${historyMenu === c.id ? `<div class="history-menu" role="menu"><button role="menuitem" data-pin-chat="${esc(c.id)}" data-pinned="${!c.pinned}">${c.pinned ? '取消置顶' : '置顶'}</button><button role="menuitem" class="danger" data-delete-chat="${esc(c.id)}" ${isRunning ? 'disabled title="请先停止任务"' : ''}>删除对话</button></div>` : ''}</div>`;
        })
        .join('') || `<p class="history-empty">${historyLoading ? '正在加载…' : historyQuery ? '未找到匹配对话' : '暂无历史对话'}</p>`;
    if (historyCursor) {
      html += `<button class="history-more" data-history-more ${historyLoading && historyLoadingMode !== 'refresh' ? 'disabled' : ''}>${historyLoading && historyLoadingMode === 'more' ? '正在加载…' : '加载更多'}</button>`;
    }
    if (html === lastHistoryHTML) return;
    lastHistoryHTML = html;
    $('history-list').innerHTML = html;
  }

  async function load(mode = 'refresh') {
    if (mode === 'refresh' && historyLoading) return;
    const revision = historyRevision;
    const request = ++historyRequest;
    const query = historyQuery;
    const cursor = mode === 'more' ? historyCursor : undefined;
    historyLoading = true;
    historyLoadingMode = mode;
    try {
      const page = await call('chat.list', { query, cursor });
      if (revision !== historyRevision || request !== historyRequest) return;
      chatItems =
        mode === 'more'
          ? [...chatItems, ...page.items.filter((c) => !chatItems.some((v) => v.id === c.id))]
          : mode === 'refresh' && historyExpanded
            ? [...page.items, ...chatItems.filter((c) => !page.items.some((v) => v.id === c.id))]
            : page.items;
      if (mode !== 'refresh' || !historyExpanded) historyCursor = page.nextCursor;
      if (mode === 'more') historyExpanded = true;
    } finally {
      if (revision === historyRevision && request === historyRequest) {
        historyLoading = false;
        historyLoadingMode = '';
        if (getState()) render();
      }
    }
  }

  async function reset() {
    historyRevision++;
    historyExpanded = false;
    historyCursor = null;
    chatItems = [];
    historyMenu = '';
    $('history-list').scrollTop = 0;
    const loading = load('reset');
    render();
    await loading;
  }

  function show(open) {
    if (open) onBeforeOpen();
    else {
      historyBatchMode = false;
      historySelected.clear();
    }
    $('history').hidden = !open;
    $('ai-panel').classList.toggle('history-open', open);
    historyMenu = '';
    if (open) {
      render();
      $('history-search').focus();
    } else {
      clearTimeout(historyTimer);
      historyQuery = '';
      $('history-search').value = '';
      historyRevision++;
      historyLoading = false;
      historyExpanded = false;
      historyCursor = null;
      chatItems = [];
      $('chat-history').focus();
      void load('reset').catch(() => {});
    }
  }

  async function confirmDelete(title, detail, trigger, onConfirm) {
    if (historyDeletePending) return;
    historyDeletePending = true;
    const state = getState();
    const expectedProfileId = state.profile?.id ?? '';
    const dialog = $('history-delete');
    try {
      let confirmed;
      if (isAiFloat) {
        $('history-delete-title').textContent = title;
        $('history-delete-text').textContent = detail;
        dialog.returnValue = 'cancel';
        dialog.showModal();
        await new Promise((resolve) => dialog.addEventListener('close', resolve, { once: true }));
        confirmed = dialog.returnValue === 'delete';
      } else {
        confirmed = await call('history.confirm.delete', { title, detail, expectedProfileId });
      }
      if (confirmed && (getState().profile?.id ?? '') === expectedProfileId) await onConfirm(expectedProfileId);
    } catch {
      // call() reports application errors.
    } finally {
      historyDeletePending = false;
      if ($('history').checkVisibility()) {
        const button = typeof trigger === 'function' ? trigger() : trigger;
        const target = button?.isConnected && !button.disabled && button.checkVisibility() ? button : $('history-search');
        target.focus({ preventScroll: true });
      }
    }
  }

  $('chat-history').onclick = () => {
    show(true);
    void reset().catch(() => {});
  };
  $('history-back').onclick = () => show(false);
  $('history-batch').onclick = () => {
    historyBatchMode = true;
    historyMenu = '';
    historySelected.clear();
    render();
  };
  $('history-batch-cancel').onclick = () => {
    historyBatchMode = false;
    historySelected.clear();
    render();
  };
  $('history-select-all').onchange = (e) => {
    const state = getState();
    const runningIds = new Set((state?.runs ?? (state?.running ? [state.running] : [])).map((r) => r.chatId).filter(Boolean));
    if (e.target.checked) {
      for (const c of chatItems) if (!runningIds.has(c.id)) historySelected.add(c.id);
    } else historySelected.clear();
    render();
  };
  $('history-list').onchange = (e) => {
    const box = e.target.closest('[data-check-chat]');
    if (!box) return;
    if (box.checked) historySelected.add(box.dataset.checkChat);
    else historySelected.delete(box.dataset.checkChat);
    render();
  };
  $('history-delete-selected').onclick = () => {
    const ids = [...historySelected];
    if (!ids.length) return;
    void confirmDelete(`删除选中的 ${ids.length} 条对话？`, '这将删除所选对话及其执行记录，无法恢复。', $('history-delete-selected'), async (expectedProfileId) => {
      const removed = await call('chat.removeMany', { ids, expectedProfileId });
      if (ids.includes(getChatId())) showChat('');
      historySelected.clear();
      historyBatchMode = false;
      await reset();
      await refresh();
      toast(`已删除 ${removed} 条对话`);
    });
  };
  $('history-delete-all').onclick = () => {
    if ($('history-delete-all').disabled) return;
    const scope = getState().incognito ? '此无痕窗口' : '当前身份';
    void confirmDelete(`清空${scope}的历史对话？`, `这将删除${scope}的所有历史对话及其执行记录，无法恢复。`, $('history-delete-all'), async (expectedProfileId) => {
      await call('chat.removeMany', { all: true, expectedProfileId });
      showChat('');
      historySelected.clear();
      historyBatchMode = false;
      await reset();
      await refresh();
      toast(`已清空${scope}的历史对话`);
    });
  };
  $('history-search').oninput = () => {
    clearTimeout(historyTimer);
    historyQuery = $('history-search').value.trim();
    historyRevision++;
    historyExpanded = false;
    historyCursor = null;
    chatItems = [];
    historyMenu = '';
    historyLoading = true;
    render();
    historyTimer = setTimeout(() => void reset().catch(() => {}), 200);
  };
  document.addEventListener('click', (e) => {
    if (historyMenu && !e.target.closest('.history-item')) {
      historyMenu = '';
      render();
    }
  });
  document.addEventListener('keydown', (e) => {
    const menu = e.target.closest('.history-menu');
    if (menu && ['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) {
      e.preventDefault();
      const items = [...menu.querySelectorAll('button:not(:disabled)')];
      const index = items.indexOf(document.activeElement);
      items[e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 : (index + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.focus();
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('history').hidden && !document.querySelector('dialog[open]')) {
      if (historyMenu) {
        const id = historyMenu;
        historyMenu = '';
        render();
        [...document.querySelectorAll('[data-history-menu]')].find((b) => b.dataset.historyMenu === id)?.focus();
      } else show(false);
    }
  });

  async function handleClick(d) {
    if (d.chat) {
      await onSelectChat(d.chat);
      show(false);
      return true;
    }
    if (d.toggleChat) {
      if (historySelected.has(d.toggleChat)) historySelected.delete(d.toggleChat);
      else historySelected.add(d.toggleChat);
      render();
      return true;
    }
    if (d.historyMenu) {
      historyMenu = historyMenu === d.historyMenu ? '' : d.historyMenu;
      render();
      const row = [...document.querySelectorAll('[data-history-menu]')].find((b) => b.dataset.historyMenu === d.historyMenu);
      (row?.closest('.history-item').querySelector('[role="menuitem"]') ?? row)?.focus();
      return true;
    }
    if (d.pinChat) {
      try {
        await call('chat.pin', { id: d.pinChat, pinned: d.pinned === 'true' });
        await reset();
      } catch {}
      return true;
    }
    if (d.deleteChat) {
      const id = d.deleteChat;
      historyMenu = '';
      render();
      const trigger = () => [...$('history-list').querySelectorAll('[data-history-menu]')].find((button) => button.dataset.historyMenu === id);
      void confirmDelete('删除对话？', '这将删除该对话及其执行记录，无法恢复。', trigger, async (expectedProfileId) => {
        await call('chat.remove', { id, expectedProfileId });
        if (getChatId() === id) showChat('');
        await reset();
        await refresh();
      });
      return true;
    }
    if ('historyMore' in d && historyLoadingMode !== 'more' && historyCursor) {
      try {
        await load('more');
      } catch {}
      return true;
    }
    return false;
  }

  async function resetForProfile() {
    clearTimeout(historyTimer);
    historySelected.clear();
    historyBatchMode = false;
    historyQuery = '';
    $('history-search').value = '';
    await reset();
  }

  return {
    render,
    load,
    reset,
    resetForProfile,
    show,
    handleClick,
  };
}
