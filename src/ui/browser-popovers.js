import { escapeHTML as esc } from './html.js';
import { icon } from './icons.js';
import { createNameEditor, createRecordMenu } from './browser-controls.js';
import { formatDayLabel } from './context-meter.js';

const DOWNLOAD_RING_C = 75.4;

export function createBrowserPopovers({ $, isAiFloat, getState, getSection, call, act, api, refresh, toast, resetHistory, confirmSettingsChange }) {
  let omniboxTimer;
  function updateOmnibox() {
    if (isAiFloat) return;
    const rect = $('navigate').getBoundingClientRect();
    void act('omnibox.open', {
      open: true,
      x: Math.round(rect.left),
      y: Math.round(rect.bottom + 4),
      width: Math.round(rect.width),
      query: $('url').value,
    });
  }

  $('new-tab').onclick = () => act('tab.new');
  $('tabs').onclick = (e) => {
    const close = e.target.closest('[data-close-tab]');
    if (close) act('tab.close', { id: close.dataset.closeTab });
    else {
      const t = e.target.closest('[data-tab]');
      if (t) act('tab.select', { id: t.dataset.tab });
    }
  };
  $('tabs').oncontextmenu = (e) => {
    const t = e.target.closest('[data-tab]');
    if (!t) return;
    e.preventDefault();
    void act('tab.menu', { id: t.dataset.tab });
  };
  $('tabs').onkeydown = (e) => {
    if (e.key === 'Enter' || e.key === ' ') e.target.closest('[data-tab]')?.click();
  };
  document.querySelectorAll('[data-window]').forEach((b) => (b.onclick = () => act('window', { action: b.dataset.window })));
  $('navigate').onsubmit = (e) => {
    e.preventDefault();
    $('url').blur();
    void act('omnibox.open', { open: false });
    act('navigate', { url: $('url').value });
  };
  $('url').onfocus = () => updateOmnibox();
  $('url').oninput = () => {
    clearTimeout(omniboxTimer);
    omniboxTimer = setTimeout(updateOmnibox, 120);
  };
  $('url').onblur = () => {
    clearTimeout(omniboxTimer);
    setTimeout(() => void act('omnibox.open', { open: false }), 150);
  };
  $('url').onkeydown = (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      void act('omnibox.nav', { key: e.key });
    } else if (e.key === 'Escape') {
      void act('omnibox.open', { open: false });
      $('url').blur();
    }
  };

  async function openBookmarkPopover() {
    const state = getState();
    const active = state?.tabs?.find((t) => t.id === state.active);
    if (!active?.url) return;
    const rect = $('bookmark-toggle').getBoundingClientRect();
    void act('bookmark.popover', { open: true, anchorRight: Math.round(rect.right) });
  }
  $('bookmark-toggle').onclick = () => void openBookmarkPopover();

  let activeBookmarkFolder = '';
  let bookmarkFoldersCache = [];
  let bookmarkSearchTimer;
  let browserHistorySearchTimer;
  const recordMenu = createRecordMenu($('record-menu'));
  const nameEditor = createNameEditor($('name-editor-template').content.firstElementChild.cloneNode(true));
  const browserListMarkup = new WeakMap();
  let editorPage;
  let editorProfileId;
  let bookmarkProfileId;
  let bookmarkRequest = 0;
  let browserHistoryRequest = 0;
  let historySubTab = 'visits';

  function syncBrowserControls(page) {
    const state = getState();
    recordMenu.sync();
    if (editorPage && (editorPage !== page || editorProfileId !== state.profile?.id || (page === 'settings' && getSection() !== 'profiles'))) {
      nameEditor.close();
      editorPage = null;
    }
  }

  function updateBrowserList(id, markup) {
    const list = $(id);
    if (browserListMarkup.get(list) === markup) return;
    const editorFocused = list.contains(document.activeElement) && nameEditor.isFocused();
    list.innerHTML = markup;
    browserListMarkup.set(list, markup);
    nameEditor.sync(editorFocused);
    recordMenu.sync();
  }

  function recordMenuButton(type, id, label, folderId = '') {
    return `<button type="button" class="record-more" data-record-menu="${type}" data-record-id="${esc(id)}" data-folder-id="${esc(folderId)}" aria-label="${esc(label)}" title="更多操作" aria-haspopup="menu" aria-controls="record-menu" aria-expanded="false">${icon('moreVertical')}</button>`;
  }

  function walkFolderTree(folders, visit) {
    const byParent = new Map();
    for (const f of folders) {
      const p = f.parentId || '';
      if (!byParent.has(p)) byParent.set(p, []);
      byParent.get(p).push(f);
    }
    const walk = (parentId, depth) => {
      for (const f of byParent.get(parentId) || []) {
        visit(f, depth);
        walk(f.id, depth + 1);
      }
    };
    walk('', 0);
  }

  function formatTimeHM(ts) {
    const d = new Date(ts || 0);
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }

  async function loadBookmarks() {
    const state = getState();
    const request = ++bookmarkRequest;
    const profileId = state.profile?.id;
    if (bookmarkProfileId !== profileId) {
      bookmarkProfileId = profileId;
      activeBookmarkFolder = profileId ? `${profileId}:bar` : 'bar';
    }
    try {
      const bmQuery = $('bookmark-search').value.trim();
      let bRes = await call('bookmark.list', { folderId: bmQuery ? '' : activeBookmarkFolder, query: bmQuery });
      if (request !== bookmarkRequest || profileId !== getState().profile?.id) return;
      bookmarkFoldersCache = bRes.folders ?? [];
      $('bookmark-folder-add').disabled = !bookmarkFoldersCache.length;
      if (bookmarkFoldersCache.length && !bookmarkFoldersCache.some((f) => f.id === activeBookmarkFolder)) {
        activeBookmarkFolder = bookmarkFoldersCache[0].id;
        if (!bmQuery) bRes = await call('bookmark.list', { folderId: activeBookmarkFolder });
        if (request !== bookmarkRequest || profileId !== getState().profile?.id) return;
      }
      const treeRows = [];
      walkFolderTree(bookmarkFoldersCache, (f, depth) => {
        treeRows.push(
          `<div class="bookmark-folder-row${!bmQuery && f.id === activeBookmarkFolder ? ' active' : ''}" data-folder-row="${esc(f.id)}" data-depth="${Math.min(depth, 6)}"><button type="button" class="bookmark-folder-btn" data-bm-folder="${esc(f.id)}"${!bmQuery && f.id === activeBookmarkFolder ? ' aria-current="true"' : ''}>${icon('folder')}<span>${esc(f.name)}</span></button>${f.parentId ? recordMenuButton('folder', f.id, `文件夹“${f.name}”的操作`) : ''}</div>`,
        );
      });
      updateBrowserList('bookmark-folders', treeRows.join(''));
      const curFolder = bookmarkFoldersCache.find((f) => f.id === activeBookmarkFolder);
      $('bookmark-folder-title').textContent = bmQuery ? `搜索：${bmQuery}` : curFolder?.name ?? '书签栏';
      updateBrowserList(
        'bookmark-list',
        (bRes.items ?? [])
          .map(
            (b) =>
              `<div class="browser-record"><button type="button" class="browser-record-open" data-record-url="${esc(b.url)}"><span class="browser-record-title">${esc(b.title)}</span><span class="browser-record-url">${esc(b.url)}</span></button>${recordMenuButton('bookmark', b.id, `书签“${b.title}”的操作`, b.folderId)}</div>`,
          )
          .join('') || `<div class="browser-records-empty">${bmQuery ? '没有匹配的书签' : '此文件夹暂无书签'}</div>`,
      );
    } catch {}
  }

  function renderProfiles() {
    const list = $('profile-list');
    if (!list) return;
    const state = getState();
    const items = state?.profiles ?? [];
    const activeId = state?.incognito ? '' : state?.profile?.id ?? '';
    updateBrowserList(
      'profile-list',
      items
        .map((p) => {
          const isCurrent = p.id === activeId;
          return `<article class="config-card profile-row" data-profile-row="${esc(p.id)}"><div class="config-top"><div class="profile-card-title"><span class="profile-dot" data-avatar-color="${esc(p.avatarColor || '#2f6f4e')}"></span><h3>${esc(p.name)}</h3>${isCurrent ? '<span class="badge">当前使用</span>' : ''}</div><div class="profile-actions">${isCurrent ? '' : `<button type="button" class="text-button" data-profile-select="${esc(p.id)}">切换</button>`}${recordMenuButton('profile', p.id, `身份“${p.name}”的操作`)}</div></div></article>`;
        })
        .join('') || '<div class="browser-records-empty">暂无本地身份</div>',
    );
    for (const dot of list.querySelectorAll('[data-avatar-color]')) dot.style.backgroundColor = dot.dataset.avatarColor;
  }

  async function loadBrowserHistory() {
    const state = getState();
    const request = ++browserHistoryRequest;
    const profileId = state.profile?.id;
    try {
      const q = $('browser-history-search').value;
      if (historySubTab === 'searches') {
        const sRes = await call('searchHistory.list', { query: q });
        if (request !== browserHistoryRequest || profileId !== getState().profile?.id) return;
        let lastDay = '';
        updateBrowserList(
          'browser-history-list',
          (sRes.items ?? [])
            .map((s) => {
              const day = formatDayLabel(s.searchedAt);
              const head = day !== lastDay ? `<h3 class="history-day-group">${esc(day)}</h3>` : '';
              lastDay = day;
              return `${head}<div class="browser-record"><span class="browser-record-time">${esc(formatTimeHM(s.searchedAt))}</span><button type="button" class="browser-record-open" data-record-url="${esc(s.query)}"><span class="browser-record-title">${esc(s.query)}</span><span class="browser-record-url">搜索词 · ${esc(s.engineId || 'bing')} · ${s.count || 1} 次</span></button>${recordMenuButton('search', s.id, `搜索记录“${s.query}”的操作`)}</div>`;
            })
            .join('') || '<div class="browser-records-empty">暂无地址栏搜索记录</div>',
        );
        return;
      }
      const hRes = await call('history.list', { query: q });
      if (request !== browserHistoryRequest || profileId !== getState().profile?.id) return;
      let lastDay = '';
      updateBrowserList(
        'browser-history-list',
        (hRes.items ?? [])
          .map((h) => {
            const day = formatDayLabel(h.visitedAt);
            const head = day !== lastDay ? `<h3 class="history-day-group">${esc(day)}</h3>` : '';
            lastDay = day;
            return `${head}<div class="browser-record"><span class="browser-record-time">${esc(formatTimeHM(h.visitedAt))}</span><button type="button" class="browser-record-open" data-record-url="${esc(h.url)}"><span class="browser-record-title">${esc(h.title)}</span><span class="browser-record-url">${esc(h.url)}</span></button>${recordMenuButton('history', h.id, `历史记录“${h.title}”的操作`)}</div>`;
          })
          .join('') || '<div class="browser-records-empty">暂无浏览历史</div>',
      );
    } catch {}
  }

  $('bookmark-search').oninput = () => {
    clearTimeout(bookmarkSearchTimer);
    bookmarkSearchTimer = setTimeout(() => void loadBookmarks(), 200);
  };
  $('browser-history-search').oninput = () => {
    clearTimeout(browserHistorySearchTimer);
    browserHistorySearchTimer = setTimeout(() => void loadBrowserHistory(), 200);
  };
  document.querySelectorAll('[data-history-tab]').forEach(
    (btn) =>
      (btn.onclick = () => {
        historySubTab = btn.dataset.historyTab;
        document.querySelectorAll('[data-history-tab]').forEach((b) => {
          const selected = b.dataset.historyTab === historySubTab;
          b.classList.toggle('active', selected);
          b.setAttribute('aria-pressed', String(selected));
        });
        void loadBrowserHistory();
      }),
  );
  $('browser-history-clear').onclick = () =>
    void confirmSettingsChange('清空全部历史？', '这将永久删除当前身份下的浏览历史与地址栏搜索词记录，无法恢复。', '清空', async () => {
      await call('browser.clearData', { range: 'all', history: true, searchHistory: true });
      await loadBrowserHistory();
      toast('已清空全部历史');
    });

  function editBrowserName(type, id = '') {
    const state = getState();
    const folder = type === 'folder';
    const creating = !id;
    const item = (folder ? bookmarkFoldersCache : state.profiles ?? []).find((entry) => entry.id === id);
    if (!creating && !item) return;
    const createId = folder ? 'bookmark-folder-create' : 'profile-create';
    const addId = folder ? 'bookmark-folder-add' : 'profile-add-btn';
    const locate = () => (creating ? $(createId) : document.querySelector(`[data-${type}-row="${CSS.escape(id)}"]`));
    const parentId = activeBookmarkFolder;
    editorPage = folder ? 'bookmarks' : 'settings';
    editorProfileId = state.profile?.id;
    nameEditor.open({
      locate,
      creating,
      label: folder ? '文件夹名称' : '身份名称',
      maxLength: folder ? 120 : 60,
      name: item?.name ?? '',
      focusTarget: () => locate()?.querySelector('.record-more') ?? $(addId),
      save: async (name) => {
        if (folder) {
          if (creating) {
            const created = await api.invoke('bookmark.folder.create', { name, parentId });
            activeBookmarkFolder = created.id;
            $('bookmark-search').value = '';
          } else await api.invoke('bookmark.folder.rename', { id, name });
          await loadBookmarks();
        } else {
          await api.invoke(creating ? 'profile.create' : 'profile.update', creating ? { name } : { id, name });
          if (creating) await resetHistory().catch(() => {});
          await refresh();
          if (creating) toast('已创建并切换到新身份');
        }
      },
    });
  }
  $('bookmark-folder-add').onclick = () => editBrowserName('folder');

  function removeRecord(trigger, method, update, fallback, params = {}) {
    const { recordMenu: type, recordId: id } = trigger.dataset;
    const selector = `[data-record-menu="${type}"]`;
    const buttons = [...document.querySelectorAll(selector)];
    const index = buttons.indexOf(trigger);
    const nextId = (buttons[index + 1] ?? buttons[index - 1])?.dataset.recordId;
    void (async () => {
      try {
        await call(method, { id, ...params });
        const restoreFocus = document.activeElement === trigger;
        await update();
        if (restoreFocus && document.activeElement === document.body) {
          const next = nextId && document.querySelector(`${selector}[data-record-id="${CSS.escape(nextId)}"]`);
          (next || $(fallback)).focus({ preventScroll: true });
        }
      } catch {}
    })();
  }

  async function removeBookmarkFolder(folder) {
    const id = folder.id;
    const profileId = getState().profile?.id;
    async function update() {
      await loadBookmarks();
      if (document.activeElement === document.body) $('bookmark-folder-add').focus();
    }
    try {
      if (await call('bookmark.folder.remove', { id, onlyIfEmpty: true })) {
        await update();
        return;
      }
      if (getState().profile?.id !== profileId || $('bookmarks-page').hidden) return;
      await confirmSettingsChange(`删除文件夹“${folder.name}”？`, '将同时删除该文件夹及其子文件夹内的所有书签，无法恢复。', '删除', async () => {
        await call('bookmark.folder.remove', { id });
        await update();
      });
    } catch {}
  }

  function toggleRecordMenu(trigger, edge) {
    const state = getState();
    const { recordMenu: type, recordId: id, folderId } = trigger.dataset;
    let items;
    if (type === 'folder') {
      const folder = bookmarkFoldersCache.find((entry) => entry.id === id);
      if (!folder) return;
      items = [
        { text: '重命名', action: () => editBrowserName('folder', id) },
        { text: '删除文件夹', action: () => void removeBookmarkFolder(folder) },
      ];
    } else if (type === 'profile') {
      const profile = state.profiles.find((entry) => entry.id === id);
      if (!profile) return;
      items = [
        { text: '重命名', action: () => editBrowserName('profile', id) },
        {
          text: '删除身份',
          action: () =>
            void confirmSettingsChange(`删除身份“${profile.name}”？`, '将永久删除该身份的历史记录、书签、网站登录状态和 AI 对话，无法恢复。', '删除身份', async () => {
              await call('profile.delete', { id });
              await resetHistory().catch(() => {});
              await refresh();
              toast('身份及关联数据已删除');
            }),
        },
      ];
    } else if (type === 'bookmark') {
      items = [
        {
          text: '移动到文件夹…',
          keepOpen: true,
          action: () => {
            const folders = [];
            walkFolderTree(bookmarkFoldersCache, (folder, depth) =>
              folders.push({
                text: `${'　'.repeat(Math.min(depth, 6))}${folder.name}`,
                current: folder.id === folderId,
                action: () => {
                  if (folder.id !== folderId) removeRecord(trigger, 'bookmark.move', loadBookmarks, 'bookmark-search', { folderId: folder.id });
                },
              }),
            );
            recordMenu.open(trigger, folders, { label: '移动到文件夹' });
          },
        },
        { text: '删除书签', action: () => removeRecord(trigger, 'bookmark.remove', loadBookmarks, 'bookmark-search') },
      ];
    } else {
      const method = type === 'search' ? 'searchHistory.remove' : 'history.remove';
      items = [{ text: '删除记录', action: () => removeRecord(trigger, method, loadBrowserHistory, 'browser-history-search') }];
    }
    recordMenu.toggle(trigger, items, { edge });
  }

  $('workspace').addEventListener('keydown', (event) => {
    const trigger = event.target.closest('[data-record-menu]');
    if (!trigger || !['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    toggleRecordMenu(trigger, event.key === 'ArrowUp' ? 'last' : 'first');
  });
  $('workspace').addEventListener('click', async (e) => {
    const more = e.target.closest('[data-record-menu]');
    if (more) {
      toggleRecordMenu(more);
      return;
    }
    const folderBtn = e.target.closest('[data-bm-folder]');
    if (folderBtn) {
      activeBookmarkFolder = folderBtn.dataset.bmFolder;
      $('bookmark-search').value = '';
      await loadBookmarks();
      return;
    }
    const openBtn = e.target.closest('[data-record-url]');
    if (openBtn) {
      await act('navigate', { url: openBtn.dataset.recordUrl });
      return;
    }
    const selProf = e.target.closest('[data-profile-select]');
    if (selProf) {
      try {
        await call('profile.select', { id: selProf.dataset.profileSelect });
        await resetHistory().catch(() => {});
        await refresh();
        toast('已切换身份');
      } catch {}
    }
  });

  $('profile-toggle').onclick = () => {
    if (!getState()?.incognito) void act('navigate', { url: 'dv://settings/profiles' });
  };
  const onboardingDialog = $('profile-onboarding');
  onboardingDialog.addEventListener('cancel', (event) => event.preventDefault());
  onboardingDialog.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') event.preventDefault();
  });
  $('onboarding-profile-name').onkeydown = (event) => {
    if (event.key === 'Enter' && !event.isComposing && !event.repeat) $('onboarding-local').click();
  };
  $('onboarding-local').onclick = async () => {
    const button = $('onboarding-local');
    const errorMessage = $('onboarding-error');
    button.disabled = true;
    errorMessage.hidden = true;
    try {
      await api.invoke('profile.create', { name: $('onboarding-profile-name').value.trim() });
      await resetHistory().catch(() => {});
      await refresh();
    } catch (error) {
      errorMessage.textContent = error.message.replace(/^Error invoking remote method '[^']+': Error: /, '');
      errorMessage.hidden = false;
      $('onboarding-profile-name').focus();
    } finally {
      button.disabled = false;
    }
  };
  $('onboarding-exit').onclick = () => void act('window', { action: 'close' });
  $('profile-add-btn').onclick = () => editBrowserName('profile');
  $('profile-incognito-btn').onclick = () => void act('window.newIncognito', {});

  $('search-form').onsubmit = (e) => {
    e.preventDefault();
    act('navigate', { url: $('search').value });
  };
  $('back').onclick = () => act('navigation', { action: 'back' });
  $('forward').onclick = () => act('navigation', { action: 'forward' });
  $('reload').onclick = () => act('navigation', { action: getState().tabs.find((t) => t.id === getState().active)?.loading ? 'stop' : 'reload' });
  $('reload').oncontextmenu = (e) => {
    e.preventDefault();
    void act('navigation.menu');
  };
  $('retry').onclick = () => act('navigation', { action: 'reload' });
  $('cert-back').onclick = () => void act('cert.back', { tabId: getState()?.active ?? '' });
  $('cert-advanced').onclick = () => {
    const next = $('cert-details').hidden;
    $('cert-details').hidden = !next;
    $('cert-advanced').setAttribute('aria-expanded', String(next));
  };
  $('cert-proceed').onclick = () => void act('cert.proceed', { tabId: getState()?.active ?? '' });
  $('settings-toggle').onclick = () => {
    const rect = $('settings-toggle').getBoundingClientRect();
    void act('browser.menu', { open: true, anchorRight: Math.round(rect.right) });
  };
  document.querySelectorAll('[data-open]').forEach((b) => (b.onclick = () => act('navigate', { url: b.dataset.open })));

  function renderDownloads() {
    const state = getState();
    const list = state?.downloads ?? [];
    $('downloads-toggle').setAttribute('aria-expanded', String(!!state?.downloadsOpen));
    if (!list.length) {
      $('downloads-ring').hidden = true;
      $('downloads-dot').hidden = true;
      return;
    }
    const progressing = list.filter((item) => item.state === 'progressing');
    const active = progressing.length > 0;
    const totalBytes = progressing.reduce((sum, item) => sum + (item.totalBytes > 0 ? item.totalBytes : 0), 0);
    const receivedBytes = progressing.reduce((sum, item) => sum + (item.totalBytes > 0 ? item.receivedBytes : 0), 0);
    const hasKnownRing = active && totalBytes > 0;
    $('downloads-ring').hidden = !hasKnownRing;
    if (hasKnownRing) {
      const ratio = Math.max(0, Math.min(1, receivedBytes / totalBytes));
      $('downloads-ring-fill').style.strokeDashoffset = (DOWNLOAD_RING_C * (1 - ratio)).toFixed(2);
    }
    $('downloads-dot').hidden = !(active && !hasKnownRing);
  }

  $('downloads-toggle').onclick = () => {
    const rect = $('downloads-toggle').getBoundingClientRect();
    void act('downloads.toggle', { open: !getState()?.downloadsOpen, anchorRight: Math.round(rect.right) });
  };
  document.addEventListener('pointerdown', (e) => {
    if (getState()?.downloadsOpen && !e.target.closest('.downloads-picker')) void act('downloads.toggle', { open: false });
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !document.querySelector('dialog[open]') && getState()?.downloadsOpen) {
      void act('downloads.toggle', { open: false });
      $('downloads-toggle').focus();
    }
  });

  return {
    openBookmarkPopover,
    syncBrowserControls,
    loadBookmarks,
    renderProfiles,
    loadBrowserHistory,
    renderDownloads,
  };
}
