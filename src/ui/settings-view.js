import { escapeHTML as esc } from './html.js';
import { bindDropdown } from './dropdown.js';
import { createRecordMenu } from './browser-controls.js';
import { createCredentialEditor } from './credential-editor.js';
import { builtinSkillStatus } from './skill-picker.js';
import { DEFAULT_CONTEXT_WINDOW, formatTokens } from './context-meter.js';

export function createSettingsView({ $, getState, setSection, call, act, api, refresh, toast, render, renderTools, setModelChoice }) {
  const settingsConfirm = $('settings-confirm');
  let settingsConfirmationPending = false;

  async function confirmSettingsChange(title, detail, label, action) {
    if (settingsConfirmationPending) return;
    settingsConfirmationPending = true;
    try {
      $('settings-confirm-title').textContent = title;
      $('settings-confirm-detail').textContent = detail;
      $('settings-confirm-action').textContent = label;
      settingsConfirm.returnValue = 'cancel';
      settingsConfirm.showModal();
      await new Promise((resolve) => settingsConfirm.addEventListener('close', resolve, { once: true }));
      if (settingsConfirm.returnValue === 'confirm') await action();
    } catch {
      // call() already reports the failure.
    } finally {
      settingsConfirmationPending = false;
    }
  }

  const settingsRemovals = [
    {
      flag: 'modelRemove',
      list: 'models',
      method: 'model.remove',
      title: '移除模型？',
      effect: '将移除此模型的连接配置和应用内保存的 API Key。对话历史会保留。',
    },
    {
      flag: 'skillRemove',
      list: 'skills',
      method: 'skill.remove',
      title: '移除技能？',
      effect: '将移除此技能配置，并删除应用内已导入的技能文件（原导入源目录不受影响）。',
    },
    {
      flag: 'mcpRemove',
      list: 'mcp',
      method: 'mcp.remove',
      title: '移除 MCP 服务？',
      effect: '将移除此服务的连接配置和保存的凭据。',
    },
  ];

  const inlineEditors = {
    'model-form': { section: 'section-models', list: 'model-list', attr: 'data-model-card' },
    'mcp-form': { section: 'section-mcp', list: 'mcp-list', attr: 'data-mcp-card' },
    'builtin-credential-form': { section: 'section-mcp', list: 'mcp-list', attr: 'data-mcp-card' },
  };
  const configCardMarkup = new WeakMap();
  const credentialEditors = {};

  const mcpTypePicker = bindDropdown($('mcp-type-trigger'), $('mcp-type-menu'), (option) => {
    $('mcp-type').value = option.dataset.value;
    mcpType();
  });
  function mcpType() {
    const http = $('mcp-type').value === 'http';
    $('mcp-http').hidden = !http;
    $('mcp-stdio').hidden = http;
  }

  const modelReasoningPicker = bindDropdown($('model-reasoning-trigger'), $('model-reasoning-menu'), (option) => {
    $('model-reasoning').value = option.dataset.value;
  });

  function placeEditor(formId, id = '') {
    const cfg = inlineEditors[formId];
    const form = $(formId);
    const list = $(cfg.list);
    const sec = $(cfg.section);
    const slot = id ? [...list.children].find((el) => el.firstElementChild?.getAttribute(cfg.attr) === id) : null;
    const parent = slot ?? sec;
    if (form.parentElement !== parent) parent.appendChild(form);
  }

  for (const [formId, inputId, read] of [
    ['model-form', 'model-key', (id) => call('model.key.get', { id })],
    [
      'mcp-form',
      'mcp-secrets',
      async (id) => {
        const secrets = await call('mcp.secrets.get', { id });
        return Object.keys(secrets).length ? JSON.stringify(secrets, null, 2) : '';
      },
    ],
    [
      'builtin-credential-form',
      'builtin-token',
      async (id) => {
        const server = getState().settings.mcp.find((item) => item.id === id);
        const key = server?.package?.credentialKey;
        const secrets = await call('mcp.secrets.get', { id });
        return secrets[key] ?? '';
      },
    ],
  ]) {
    const form = $(formId);
    const status = document.createElement('p');
    status.className = 'field-hint';
    status.setAttribute('role', 'status');
    form.insertBefore(status, form.querySelector(':scope > :is(.form-actions,.mcp-form-footer)'));
    credentialEditors[formId] = createCredentialEditor({ input: $(inputId), submit: form.querySelector('[type="submit"]'), status, read });
  }

  function closeCredentialEditor(id) {
    const form = $(id);
    form.hidden = true;
    form.reset();
    credentialEditors[id].reset();
    placeEditor(id);
    if (id === 'mcp-form') {
      mcpTypePicker.close();
      mcpTypePicker.setValue('stdio');
      mcpType();
    }
  }

  function closeCredentialEditors() {
    for (const id of Object.keys(credentialEditors)) if (!$(id).hidden) closeCredentialEditor(id);
  }

  function renderConfigCards(listId, attr, items, renderCard, emptyMessage) {
    const list = $(listId);
    const slots = new Map([...list.children].map((slot) => [slot.firstElementChild?.getAttribute(attr), slot]));
    const cards = items.length ? items.map((item) => [item.id, renderCard(item)]) : [[null, `<div class="empty-list">${emptyMessage}</div>`]];
    let position = list.firstElementChild;
    for (const [id, markup] of cards) {
      const existing = slots.get(id);
      const slot = existing ?? document.createElement('div');
      slots.delete(id);
      if (configCardMarkup.get(slot) !== markup) {
        const template = document.createElement('template');
        template.innerHTML = markup;
        const card = template.content.firstElementChild;
        const previous = slot.firstElementChild;
        if (previous) {
          const details = card.querySelector('details');
          if (details) details.open = previous.querySelector('details')?.open ?? false;
          previous.replaceWith(card);
        } else slot.append(card);
        configCardMarkup.set(slot, markup);
      }
      if (!existing) list.insertBefore(slot, position);
      else if (slot !== position) list.moveBefore(slot, position);
      position = slot.nextElementSibling;
    }
    for (const slot of slots.values()) {
      for (const form of slot.querySelectorAll('form.editor')) placeEditor(form.id);
      slot.remove();
    }
  }

  function editModel(id) {
    closeCredentialEditors();
    const m = getState().settings.models.find((item) => item.id === id);
    $('model-form').hidden = false;
    $('model-id').value = m?.id ?? '';
    $('model-name').value = m?.name ?? '';
    $('model-base').value = m?.baseURL ?? '';
    $('model-name-id').value = m?.model ?? '';
    $('model-context').value = m?.contextWindow ?? DEFAULT_CONTEXT_WINDOW;
    $('model-reasoning').value = m?.reasoningEffort ?? '';
    modelReasoningPicker.close();
    modelReasoningPicker.setValue($('model-reasoning').value);
    $('model-key').placeholder = '输入 API Key（可选）';
    $('model-form-title').textContent = m ? '编辑模型' : '添加模型';
    placeEditor('model-form', m?.id);
    void credentialEditors['model-form'].load(m?.id);
    $('model-name').focus({ preventScroll: true });
    $('model-form').scrollIntoView({ block: 'start' });
  }

  function editMCP(id) {
    closeCredentialEditors();
    const m = getState().settings.mcp.find((item) => item.id === id);
    $('mcp-form').hidden = false;
    $('mcp-id').value = m?.id ?? '';
    $('mcp-name').value = m?.name ?? '';
    $('mcp-type').value = m?.type ?? 'stdio';
    mcpTypePicker.close();
    mcpTypePicker.setValue($('mcp-type').value);
    $('mcp-command').value = m?.command ?? '';
    $('mcp-args').value = JSON.stringify(m?.args ?? [], null, 2);
    $('mcp-url').value = m?.url ?? '';
    $('mcp-enabled').checked = m?.enabled ?? false;
    mcpType();
    placeEditor('mcp-form', m?.id);
    void credentialEditors['mcp-form'].load(m?.id);
    $('mcp-name').focus({ preventScroll: true });
    $('mcp-form').scrollIntoView({ block: 'start' });
  }

  function editBuiltinCredential(id) {
    const server = getState().settings.mcp.find((service) => service.id === id);
    if (!server?.package?.credentialLabel) return;
    closeCredentialEditors();
    const form = $('builtin-credential-form');
    form.dataset.serverId = server.id;
    $('builtin-credential-title').textContent = '配置 ' + server.name;
    $('builtin-credential-label').textContent = server.package.credentialLabel;
    $('builtin-credential-hint').textContent = server.package.credentialHint ?? '';
    $('builtin-credential-clear').disabled = !server.hasSecrets;
    form.hidden = false;
    placeEditor('builtin-credential-form', server.id);
    form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    void credentialEditors['builtin-credential-form'].load(server.id);
  }

  async function saveBuiltinCredential(server, token) {
    const form = $('builtin-credential-form');
    const buttons = [...form.querySelectorAll('button:not(:disabled)')];
    buttons.forEach((button) => {
      button.disabled = true;
    });
    try {
      await call('mcp.save', { value: { id: server.id, type: 'builtin', provider: server.provider, token } });
      closeCredentialEditor('builtin-credential-form');
      toast(token ? `${server.name} 令牌已保存` : `${server.name} 令牌已清除，服务已停用`);
      await refresh();
    } catch {
    } finally {
      buttons.forEach((button) => {
        button.disabled = false;
      });
    }
  }

  const searchEngineTrigger = $('search-engine-trigger');
  const searchEngineCustom = $('search-engine-custom');
  const searchEngineNames = { bing: 'Bing', google: 'Google', baidu: '百度', duckduckgo: 'DuckDuckGo', custom: '自定义' };
  let searchEngineDraft = null;
  const searchEnginePicker = bindDropdown(searchEngineTrigger, $('search-engine-menu'), (option) => {
    searchEngineDraft = { engine: option.dataset.value, customUrl: searchEngineCustom.value };
    searchEngineCustom.hidden = searchEngineDraft.engine !== 'custom';
  });

  function renderSearchEngine(prefs) {
    if (!prefs) return;
    const { engine, customUrl } = searchEngineDraft ?? prefs;
    $('search-engine-badge').textContent = searchEngineNames[prefs.engine] ?? 'Bing';
    searchEnginePicker.setValue(engine);
    searchEngineCustom.hidden = engine !== 'custom';
    if (searchEngineCustom.value !== customUrl) searchEngineCustom.value = customUrl;
  }

  searchEngineCustom.oninput = () => {
    searchEngineDraft = { engine: 'custom', customUrl: searchEngineCustom.value };
  };
  $('search-engine-save').onclick = async (event) => {
    const button = event.currentTarget;
    const preferences = searchEngineDraft ?? getState()?.browserPrefs;
    if (!preferences || button.disabled) return;
    searchEnginePicker.close();
    button.disabled = searchEngineTrigger.disabled = searchEngineCustom.disabled = true;
    try {
      const saved = await call('browser.prefs.setSearchEngine', preferences);
      await refresh();
      searchEngineDraft = null;
      renderSearchEngine(saved);
      toast('搜索引擎已更新');
    } catch {
      // call() reports the error. Keep the draft available for retry.
    } finally {
      button.disabled = searchEngineTrigger.disabled = searchEngineCustom.disabled = false;
    }
  };

  const credentialMenu = createRecordMenu($('service-credential-menu'));

  function bindCredentialMenu(trigger, edit, clear) {
    const items = [
      { text: '编辑凭据', iconName: 'settings', action: edit },
      { text: '清空凭据', iconName: 'trash', danger: true, action: clear },
    ];
    const label = trigger.getAttribute('aria-label');
    trigger.onclick = () => credentialMenu.toggle(trigger, items, { label });
    trigger.onkeydown = (event) => {
      if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
      event.preventDefault();
      credentialMenu.open(trigger, items, { label, edge: event.key === 'ArrowDown' ? 'first' : 'last' });
    };
  }

  const searchProviderEnabledEl = $('search-provider-enabled');
  const searchProviderTrigger = $('search-provider-trigger');
  const searchProviderApiKey = $('search-provider-apikey');
  const searchProviderBaseUrl = $('search-provider-baseurl');
  const searchProviderMore = $('search-provider-more');
  const searchProviderCancel = $('search-provider-cancel');
  const searchProviderSave = $('search-provider-save');
  const searchProviderNames = { tavily: 'Tavily', bocha: 'Bocha', serper: 'Serper', searxng: 'SearXNG' };
  let searchProviderDraft = null;
  let searchProviderEditing = false;
  let searchProviderBusy = false;
  function selectedSearchProvider(prefs) {
    return searchProviderDraft?.provider ?? prefs?.searchProvider ?? 'tavily';
  }

  const searchProviderPicker = bindDropdown(searchProviderTrigger, $('search-provider-menu'), (option) => {
    const prefs = getState()?.browserPrefs;
    const provider = option.dataset.value;
    if (provider === selectedSearchProvider(prefs)) return;
    searchProviderApiKey.value = '';
    searchProviderEditing = false;
    searchProviderDraft = { ...searchProviderDraft, provider };
    renderSearchProvider(prefs);
  });

  function renderSearchProvider(prefs) {
    if (!prefs || !searchProviderEnabledEl) return;
    const provider = selectedSearchProvider(prefs);
    const enabled = searchProviderDraft?.enableOnSave || !!prefs.searchProviderEnabled;
    const baseUrl = searchProviderDraft?.baseUrl ?? prefs.searchProviderBaseUrl ?? '';
    const preview = prefs.searchProviderKeyPreviews?.[provider] || '';
    const isSearx = provider === 'searxng';
    const showPreview = !isSearx && !!preview && !searchProviderEditing;
    searchProviderEnabledEl.checked = enabled;
    $('search-provider-badge').textContent = prefs.searchProviderEnabled
      ? `${searchProviderNames[prefs.searchProvider] || 'Tavily'} 已开启`
      : '默认网页解析';
    searchProviderPicker.setValue(provider);
    if (searchProviderBaseUrl.value !== baseUrl) searchProviderBaseUrl.value = baseUrl;
    $('search-provider-url-editor').hidden = !isSearx;
    $('search-provider-key-editor').hidden = isSearx || showPreview;
    $('search-provider-preview').hidden = !showPreview;
    $('search-provider-key-preview').textContent = preview;
    searchProviderApiKey.placeholder = preview ? '留空保留已保存的 API Key' : '输入 API Key';
    $('search-provider-actions').hidden = showPreview && provider === prefs.searchProvider && !searchProviderDraft?.enableOnSave;
    searchProviderCancel.hidden = !searchProviderEditing && !searchProviderDraft && !searchProviderApiKey.value;
    credentialMenu.sync();
  }

  function cancelSearchProviderEdit() {
    const prefs = getState()?.browserPrefs;
    const wasEditing = searchProviderEditing;
    searchProviderEditing = false;
    searchProviderApiKey.value = '';
    if (!wasEditing) searchProviderDraft = null;
    renderSearchProvider(prefs);
    (wasEditing ? searchProviderMore : searchProviderTrigger).focus();
  }

  async function saveSearchProvider({ enabled, clearProvider, toggle, focus } = {}) {
    if (searchProviderBusy) return;
    const prefs = getState()?.browserPrefs;
    const provider = selectedSearchProvider(prefs);
    const apiKey = provider !== 'searxng' && !toggle ? searchProviderApiKey.value.trim() : '';
    const payload = clearProvider
      ? { provider: clearProvider, clearKey: true }
      : toggle
        ? { enabled }
        : {
            enabled: enabled ?? searchProviderEnabledEl.checked,
            provider,
            ...(provider === 'searxng' ? { baseUrl: searchProviderBaseUrl.value.trim() } : {}),
            ...(apiKey ? { apiKey } : {}),
          };
    searchProviderPicker.close();
    const controls = [searchProviderSave, searchProviderCancel, searchProviderMore, searchProviderTrigger, searchProviderEnabledEl, searchProviderApiKey, searchProviderBaseUrl];
    searchProviderBusy = true;
    controls.forEach(control => { control.disabled = true; });
    let saved;
    try {
      saved = await call('browser.prefs.setSearchProvider', payload);
      if (!toggle) {
        if (!clearProvider || clearProvider === prefs.searchProvider) searchProviderDraft = null;
        searchProviderEditing = false;
        searchProviderApiKey.value = '';
      } else if (searchProviderDraft) {
        delete searchProviderDraft.enableOnSave;
      }
      await refresh();
      toast(clearProvider ? '已清空凭据' : toggle && !enabled ? '已切换为默认网页解析' : '搜索服务配置已保存');
    } catch {
      // call() reports the error.
    } finally {
      searchProviderBusy = false;
      controls.forEach(control => { control.disabled = false; });
      renderSearchProvider(saved ?? getState()?.browserPrefs);
      if (focus) {
        const target = !saved ? (clearProvider ? searchProviderMore : searchProviderSave)
          : !$('search-provider-preview').hidden ? searchProviderMore
          : provider === 'searxng' ? searchProviderBaseUrl : searchProviderApiKey;
        target.focus();
      }
    }
  }

  searchProviderBaseUrl.oninput = () => {
    searchProviderDraft = { ...searchProviderDraft, baseUrl: searchProviderBaseUrl.value };
    searchProviderCancel.hidden = false;
  };
  searchProviderApiKey.oninput = () => renderSearchProvider(getState()?.browserPrefs);
  searchProviderEnabledEl.onchange = () => {
    const prefs = getState()?.browserPrefs;
    const nextEnabled = searchProviderEnabledEl.checked;
    const provider = selectedSearchProvider(prefs);
    const hasSavedConfig = provider === 'searxng' ? !!prefs?.searchProviderBaseUrl : !!prefs?.searchProviderKeyPreviews?.[provider];
    if (nextEnabled && (provider !== prefs?.searchProvider || !hasSavedConfig || searchProviderDraft?.baseUrl !== undefined || searchProviderEditing)) {
      searchProviderDraft = { ...searchProviderDraft, enableOnSave: true };
      renderSearchProvider(prefs);
      (provider === 'searxng' ? searchProviderBaseUrl : $('search-provider-preview').hidden ? searchProviderApiKey : searchProviderSave).focus();
      toast('请先保存搜索服务配置');
      return;
    }
    void saveSearchProvider({ enabled: nextEnabled, toggle: true });
  };
  searchProviderSave.onclick = () => { void saveSearchProvider({ focus: true }); };
  searchProviderCancel.onclick = cancelSearchProviderEdit;
  bindCredentialMenu(searchProviderMore, () => {
    searchProviderEditing = true;
    renderSearchProvider(getState()?.browserPrefs);
    searchProviderApiKey.focus();
  }, () => {
    const prefs = getState()?.browserPrefs;
    const provider = selectedSearchProvider(prefs);
    const name = searchProviderNames[provider];
    const effect = provider === prefs?.searchProvider && prefs.searchProviderEnabled ? '搜索将切回默认网页解析。' : '';
    void confirmSettingsChange('清空凭据？', `将删除本地保存的 ${name} API Key。${effect}`, '清空凭据', () => saveSearchProvider({ clearProvider: provider, focus: true }));
  });

  const modalEnabledEl = $('modal-enabled');
  const modalTokenIdEl = $('modal-token-id');
  const modalTokenSecretEl = $('modal-token-secret');
  const modalMore = $('modal-more');
  const modalCancel = $('modal-cancel');
  const modalSaveEl = $('modal-save');
  let modalEditing = false;
  let modalBusy = false;

  function renderModalPrefs(prefs) {
    if (!prefs || !modalEnabledEl) return;
    const enabled = prefs.modalEnabled !== false;
    const idPreview = prefs.modalTokenIdPreview;
    const secretPreview = prefs.modalTokenSecretPreview;
    const hasSaved = !!(idPreview || secretPreview);
    const hasEnv = !!prefs.hasEnvModalCredentials;
    const showPreview = hasSaved && !modalEditing;
    modalEnabledEl.checked = enabled;
    let status = '未配凭据';
    if (idPreview && secretPreview) status = '本地密钥';
    else if (hasEnv) status = hasSaved ? '本地密钥与 .env' : '.env';
    else if (hasSaved) status = '凭据未填齐';
    $('modal-sandbox-badge').textContent = enabled ? `已开启（${status}）` : '已关闭';
    const missing = hasEnv ? '来自 .env' : '未填写';
    $('modal-token-id-preview').textContent = idPreview || missing;
    $('modal-token-secret-preview').textContent = secretPreview || missing;
    $('modal-preview').hidden = !showPreview;
    $('modal-credential-editor').hidden = showPreview;
    $('modal-credential-actions').hidden = showPreview;
    modalCancel.hidden = !modalEditing && !modalTokenIdEl.value && !modalTokenSecretEl.value;
    modalTokenIdEl.placeholder = idPreview ? '留空保留已保存的 Token ID' : hasEnv ? '来自 .env，可填写覆盖' : 'ak-…';
    modalTokenSecretEl.placeholder = secretPreview ? '留空保留已保存的 Token Secret' : hasEnv ? '来自 .env，可填写覆盖' : 'as-…';
    credentialMenu.sync();
  }

  function resetModalEditor() {
    modalEditing = false;
    modalTokenIdEl.value = '';
    modalTokenSecretEl.value = '';
  }

  async function saveModalPrefs({ enabled, clearCredentials, toggle, focus } = {}) {
    if (modalBusy) return;
    const tokenId = !toggle && !clearCredentials ? modalTokenIdEl.value.trim() : '';
    const tokenSecret = !toggle && !clearCredentials ? modalTokenSecretEl.value.trim() : '';
    const controls = [modalSaveEl, modalCancel, modalMore, modalEnabledEl, modalTokenIdEl, modalTokenSecretEl];
    modalBusy = true;
    controls.forEach(control => { control.disabled = true; });
    let saved;
    try {
      saved = await call('ai.prefs.setModal', {
        ...(toggle ? { enabled } : {}),
        ...(tokenId ? { tokenId } : {}),
        ...(tokenSecret ? { tokenSecret } : {}),
        ...(clearCredentials ? { clearCredentials: true } : {}),
      });
      if (!toggle) resetModalEditor();
      await refresh();
      toast(clearCredentials ? '已清空凭据' : toggle && !enabled ? '已关闭 Modal 沙箱' : 'Modal 沙箱配置已保存');
    } catch {
      // call() reports the error.
    } finally {
      modalBusy = false;
      controls.forEach(control => { control.disabled = false; });
      renderModalPrefs(saved ?? getState()?.browserPrefs);
      if (focus) {
        const target = !saved ? (clearCredentials ? modalMore : modalSaveEl)
          : $('modal-preview').hidden ? modalTokenIdEl : modalMore;
        target.focus();
      }
    }
  }

  modalEnabledEl.onchange = () => { void saveModalPrefs({ enabled: modalEnabledEl.checked, toggle: true }); };
  modalTokenIdEl.oninput = modalTokenSecretEl.oninput = () => renderModalPrefs(getState()?.browserPrefs);
  modalSaveEl.onclick = () => { void saveModalPrefs({ focus: true }); };
  modalCancel.onclick = () => {
    resetModalEditor();
    renderModalPrefs(getState()?.browserPrefs);
    ($('modal-preview').hidden ? modalTokenIdEl : modalMore).focus();
  };
  bindCredentialMenu(modalMore, () => {
    modalEditing = true;
    renderModalPrefs(getState()?.browserPrefs);
    modalTokenIdEl.focus();
  }, () => {
    const hasEnv = getState()?.browserPrefs?.hasEnvModalCredentials;
    const detail = hasEnv ? '将删除本地保存的 Modal 凭据，沙箱将使用 .env 中的凭据。' : '将删除本地保存的 Modal 凭据。重新配置后才能使用云端沙箱。';
    void confirmSettingsChange('清空凭据？', detail, '清空凭据', () => saveModalPrefs({ clearCredentials: true, focus: true }));
  });

  function renderAutofillAndDownloadPrefs(prefs) {
    if (!prefs) return;
    if ($('pref-save-password')) $('pref-save-password').checked = prefs.passwordSavePrompt !== false;
    if ($('pref-autofill-password')) $('pref-autofill-password').checked = prefs.passwordAutoFill !== false;
    if ($('pref-download-ask')) $('pref-download-ask').checked = !!prefs.downloadAskSave;
    const effectiveDir = prefs.downloadDir || prefs.defaultDownloadDir || '—';
    const downloadDirValue = $('download-dir-value');
    if (downloadDirValue && downloadDirValue.textContent !== effectiveDir) downloadDirValue.textContent = effectiveDir;
  }

  async function refreshAutofillCount() {
    try {
      const res = await call('login.list', { query: '' });
      const count = (res?.items ?? []).length;
      if ($('autofill-password-count')) $('autofill-password-count').textContent = `${count} 条`;
    } catch {}
  }

  for (const openBtn of [$('autofill-open-passwords'), $('autofill-passwords-link')]) {
    if (openBtn) openBtn.onclick = () => void act('tab.new', { url: 'dv://passwords' });
  }
  if ($('pref-save-password')) {
    $('pref-save-password').onchange = async (e) => {
      try {
        await act('browser.prefs.setAutofill', { savePrompt: e.target.checked });
        toast(e.target.checked ? '已开启密码保存提示' : '已关闭密码保存提示');
      } catch {
        renderAutofillAndDownloadPrefs(getState()?.browserPrefs);
      }
    };
  }
  if ($('pref-autofill-password')) {
    $('pref-autofill-password').onchange = async (e) => {
      try {
        await act('browser.prefs.setAutofill', { autoFill: e.target.checked });
        toast(e.target.checked ? '已开启自动填充' : '已关闭自动填充');
      } catch {
        renderAutofillAndDownloadPrefs(getState()?.browserPrefs);
      }
    };
  }
  if ($('downloads-open-popover')) {
    $('downloads-open-popover').onclick = () => {
      const rect = $('downloads-toggle').getBoundingClientRect();
      void act('downloads.toggle', { open: true, anchorRight: Math.round(rect.right) });
    };
  }
  if ($('download-dir-choose')) {
    $('download-dir-choose').onclick = async () => {
      try {
        const res = await call('browser.downloads.chooseDir', {});
        if (res) toast('默认下载目录已更新');
      } catch {}
    };
  }
  if ($('pref-download-ask')) {
    $('pref-download-ask').onchange = async (e) => {
      try {
        await act('browser.prefs.setDownloads', { askSave: e.target.checked });
        toast(e.target.checked ? '下载前将询问保存位置' : '已恢复直接保存到默认目录');
      } catch {
        renderAutofillAndDownloadPrefs(getState()?.browserPrefs);
      }
    };
  }

  let passwordsSearchTimer;
  const revealedPasswords = new Map();
  async function loadPasswords() {
    try {
      const res = await call('login.list', { query: $('passwords-search')?.value ?? '' });
      const items = res?.items ?? [];
      const neverList = res?.neverList ?? [];
      $('passwords-list').innerHTML =
        items
          .map((item) => {
            const shown = revealedPasswords.get(item.id);
            return `<div class="browser-record"><div class="browser-record-open"><span class="browser-record-title">${esc(item.origin)}</span><span class="browser-record-url">${esc(item.username || '（无用户名）')} · ${shown !== undefined ? `<code>${esc(shown)}</code>` : '••••••••'}</span></div><div class="pw-record-actions"><button type="button" data-pw-reveal="${esc(item.id)}">${shown !== undefined ? '隐藏' : '显示'}</button><button type="button" data-pw-copy="${esc(item.id)}">复制</button><button type="button" data-pw-edit="${esc(item.id)}" data-pw-origin="${esc(item.origin)}" data-pw-user="${esc(item.username || '')}">编辑</button><button type="button" class="danger" data-pw-del="${esc(item.id)}">删除</button></div></div>`;
          })
          .join('') || '<div class="browser-records-empty">暂无已保存的网站密码</div>';
      const neverSec = $('passwords-never-section');
      if (neverSec) {
        neverSec.hidden = !neverList.length;
        $('passwords-never-list').innerHTML = neverList
          .map((n) => `<div class="browser-record"><div class="browser-record-open"><span class="browser-record-title">${esc(n.origin)}</span><span class="browser-record-url">已设为永不保存密码</span></div><button type="button" data-pw-del="${esc(n.id)}">移除</button></div>`)
          .join('');
      }
    } catch {}
  }

  if ($('passwords-search')) {
    $('passwords-search').oninput = () => {
      clearTimeout(passwordsSearchTimer);
      passwordsSearchTimer = setTimeout(() => void loadPasswords(), 200);
    };
  }
  if ($('password-add-btn')) {
    $('password-add-btn').onclick = () => {
      $('password-dialog-title').textContent = '添加密码';
      $('pw-edit-id').value = '';
      $('pw-edit-origin').value = '';
      $('pw-edit-username').value = '';
      $('pw-edit-password').value = '';
      $('password-dialog').showModal();
    };
  }
  if ($('pw-dialog-cancel')) $('pw-dialog-cancel').onclick = () => $('password-dialog').close();
  if ($('password-dialog-form')) {
    $('password-dialog-form').onsubmit = async (e) => {
      e.preventDefault();
      try {
        await act('login.save', {
          id: $('pw-edit-id').value || undefined,
          origin: $('pw-edit-origin').value,
          username: $('pw-edit-username').value,
          password: $('pw-edit-password').value,
        });
        $('password-dialog').close();
        revealedPasswords.clear();
        await loadPasswords();
        toast('密码已保存');
      } catch {}
    };
  }
  if ($('passwords-page')) {
    $('passwords-page').addEventListener('click', async (e) => {
      const rev = e.target.closest('[data-pw-reveal]');
      if (rev) {
        const id = rev.dataset.pwReveal;
        if (revealedPasswords.has(id)) {
          revealedPasswords.delete(id);
          await loadPasswords();
          return;
        }
        try {
          const pw = await call('login.reveal', { id });
          revealedPasswords.set(id, pw);
          await loadPasswords();
        } catch {}
        return;
      }
      const cpy = e.target.closest('[data-pw-copy]');
      if (cpy) {
        try {
          const pw = revealedPasswords.get(cpy.dataset.pwCopy) ?? (await call('login.reveal', { id: cpy.dataset.pwCopy }));
          await navigator.clipboard.writeText(pw);
          toast('密码已复制到剪贴板');
        } catch {}
        return;
      }
      const edt = e.target.closest('[data-pw-edit]');
      if (edt) {
        const id = edt.dataset.pwEdit;
        const pw = revealedPasswords.get(id) ?? (await call('login.reveal', { id }).catch(() => ''));
        $('password-dialog-title').textContent = '编辑密码';
        $('pw-edit-id').value = id;
        $('pw-edit-origin').value = edt.dataset.pwOrigin || '';
        $('pw-edit-username').value = edt.dataset.pwUser || '';
        $('pw-edit-password').value = pw;
        $('password-dialog').showModal();
        return;
      }
      const del = e.target.closest('[data-pw-del]');
      if (del) {
        await act('login.remove', { id: del.dataset.pwDel });
        revealedPasswords.delete(del.dataset.pwDel);
        await loadPasswords();
      }
    });
  }

  const clearDataDialog = $('clear-data-dialog');
  const clearDataForm = $('clear-data-form');
  const clearDataOptions = [...clearDataForm.querySelectorAll('input[type=checkbox]')];
  const clearDataInputs = [...clearDataForm.querySelectorAll('input')];
  const clearDataSubmit = $('clear-data-run');
  const clearDataCancel = $('clear-data-cancel');
  const clearDataError = $('clear-data-error');
  let clearingData = false;
  function updateClearDataSubmit() {
    clearDataSubmit.disabled = clearingData || !clearDataOptions.some((input) => input.checked);
  }
  $('clear-data-open').onclick = () => {
    clearDataError.hidden = true;
    updateClearDataSubmit();
    clearDataDialog.showModal();
    clearDataForm.querySelector('input[name=range]:checked')?.focus();
  };
  clearDataCancel.onclick = () => clearDataDialog.close();
  clearDataDialog.oncancel = (event) => {
    if (clearingData) event.preventDefault();
  };
  clearDataForm.onchange = () => {
    clearDataError.hidden = true;
    updateClearDataSubmit();
  };
  clearDataForm.onsubmit = async (event) => {
    event.preventDefault();
    if (clearingData || clearDataSubmit.disabled) return;
    const args = { range: clearDataForm.elements.range.value };
    for (const input of clearDataOptions) args[input.name] = input.checked;
    clearingData = true;
    clearDataError.hidden = true;
    for (const input of clearDataInputs) input.disabled = true;
    clearDataCancel.disabled = true;
    clearDataSubmit.textContent = '正在清除…';
    updateClearDataSubmit();
    try {
      await api.invoke('browser.clearData', args);
      revealedPasswords.clear();
      clearDataDialog.close();
      toast('浏览数据已清理');
      await refresh();
    } catch (error) {
      clearDataError.textContent = error.message.replace(/^Error invoking remote method '[^']+': Error: /, '');
      clearDataError.hidden = false;
    } finally {
      clearingData = false;
      for (const input of clearDataInputs) input.disabled = false;
      clearDataCancel.disabled = false;
      clearDataSubmit.textContent = '清除数据';
      updateClearDataSubmit();
      if (clearDataDialog.open) clearDataSubmit.focus();
    }
  };

  document.querySelectorAll('[data-section]').forEach(
    (b) =>
      (b.onclick = () => {
        closeCredentialEditors();
        setSection(b.dataset.section);
        const active = getState()?.tabs?.find((t) => t.id === getState().active);
        if (active?.url?.startsWith('dv://settings')) void act('navigate', { url: `dv://settings/${b.dataset.section}` });
        else render();
      }),
  );
  $('model-add').onclick = () => editModel();
  $('mcp-add').onclick = () => editMCP();
  document.querySelectorAll('[data-cancel]').forEach(
    (b) =>
      (b.onclick = () => {
        closeCredentialEditor(b.dataset.cancel);
      }),
  );
  $('model-form').onsubmit = async (e) => {
    e.preventDefault();
    const form = $('model-form');
    const editor = credentialEditors['model-form'];
    const submit = form.querySelector('[type="submit"]');
    if (editor.loading || editor.saving) return;
    const id = $('model-id').value;
    const value = {
      id,
      name: $('model-name').value,
      baseURL: $('model-base').value,
      model: $('model-name-id').value,
      contextWindow: Number($('model-context').value || DEFAULT_CONTEXT_WINDOW),
      reasoningEffort: $('model-reasoning').value,
    };
    if (!id || (editor.changed && $('model-key').value)) value.key = $('model-key').value;
    editor.saving = true;
    if (submit) submit.disabled = true;
    try {
      setModelChoice(await call('model.save', { value }));
      closeCredentialEditor('model-form');
      toast('模型配置已保存');
      void refresh();
    } catch {
    } finally {
      editor.saving = false;
      if (submit) submit.disabled = false;
    }
  };
  $('mcp-form').onsubmit = async (e) => {
    e.preventDefault();
    const form = $('mcp-form');
    const editor = credentialEditors['mcp-form'];
    const submit = form.querySelector('[type="submit"]');
    if (editor.loading || editor.saving) return;
    editor.saving = true;
    if (submit) submit.disabled = true;
    try {
      const value = {
        id: $('mcp-id').value,
        name: $('mcp-name').value,
        type: $('mcp-type').value,
        command: $('mcp-command').value,
        args: JSON.parse($('mcp-args').value || '[]'),
        url: $('mcp-url').value,
        enabled: $('mcp-enabled').checked,
      };
      const input = $('mcp-secrets').value.trim();
      if (input && editor.changed) value.secrets = JSON.parse(input);
      const save = async () => {
        await call('mcp.save', { value });
        closeCredentialEditor('mcp-form');
        toast('MCP 配置已保存');
      };
      const service = getState().settings.mcp.find((m) => m.id === value.id);
      const secrets = value.secrets;
      if (service?.hasSecrets && secrets && typeof secrets === 'object' && !Array.isArray(secrets) && !Object.keys(secrets).length) {
        await confirmSettingsChange('清空 MCP 凭据？', `「${service.name}」保存的环境变量或 HTTP 请求头将被清除，表单中的其他修改也会保存。`, '清空并保存', save);
      } else await save();
    } catch (error) {
      toast(error.message);
    } finally {
      editor.saving = false;
      if (submit) submit.disabled = false;
    }
  };
  const credentialServer = () => getState().settings.mcp.find((server) => server.id === $('builtin-credential-form').dataset.serverId);
  $('builtin-credential-form').onsubmit = (e) => {
    e.preventDefault();
    if (credentialEditors['builtin-credential-form'].loading) return;
    const token = $('builtin-token').value.trim();
    const server = credentialServer();
    if (server && token) void saveBuiltinCredential(server, token);
  };
  $('builtin-credential-clear').onclick = () => {
    const server = credentialServer();
    if (server) void confirmSettingsChange(`清除 ${server.name} 令牌？`, `将清除本地保存的令牌，并停用内置 ${server.name} 服务。`, '清除令牌', () => saveBuiltinCredential(server, ''));
  };
  $('skill-import').onclick = () => act('skill.import');

  async function handleClick(b, d) {
    const state = getState();
    if (b.hasAttribute('data-filesystem-choose') || b.hasAttribute('data-filesystem-open')) {
      b.disabled = true;
      try {
        await call(b.hasAttribute('data-filesystem-choose') ? 'filesystem.choose' : 'filesystem.open');
        await refresh();
      } catch {
      } finally {
        b.disabled = false;
      }
      return true;
    }
    if (d.mcpClassify) {
      await act('mcp.tools.classify', {
        id: d.mcpClassify,
        name: d.toolName,
        fingerprint: d.fingerprint,
        classification: d.classification,
        all: d.all === 'true',
        tools: d.toolSnapshot ? JSON.parse(d.toolSnapshot) : undefined,
      });
      return true;
    }
    if (d.modelEdit) {
      editModel(d.modelEdit);
      return true;
    }
    if (d.mcpEdit) {
      editMCP(d.mcpEdit);
      return true;
    }
    if (d.builtinCredentialEdit) {
      editBuiltinCredential(d.builtinCredentialEdit);
      return true;
    }
    if (d.skillService) {
      const server = state.settings.mcp.find((item) => item.id === d.skillService);
      setSection('mcp');
      render();
      if (server?.package?.credentialLabel && !server.hasSecrets) editBuiltinCredential(server.id);
      return true;
    }
    if (d.skillDirectory) {
      await act('skill.openDirectory', { id: d.skillDirectory, source: d.skillSource ?? 'external' });
      return true;
    }
    if (d.skillRefresh) {
      b.disabled = true;
      toast('正在同步技能…');
      try {
        const result = await call('skill.refresh', { id: d.skillRefresh });
        if (result?.updated) {
          toast(`已同步更新（${result.fileCount ?? 0} 个文件）`);
        } else {
          toast('技能已是最新，无需更新');
        }
      } catch {
      } finally {
        b.disabled = false;
      }
      return true;
    }
    const removal = settingsRemovals.find(({ flag }) => d[flag]);
    if (removal) {
      const id = d[removal.flag];
      const item = state.settings[removal.list].find((config) => config.id === id);
      if (item) await confirmSettingsChange(removal.title, `「${item.name}」${removal.effect}`, '确认移除', () => act(removal.method, { id }));
      return true;
    }
    for (const [key, method] of [
      ['skillToggle', 'skill.toggle'],
      ['mcpToggle', 'mcp.toggle'],
    ]) {
      if (d[key]) {
        await act(method, { id: d[key], enabled: d.enabled === 'true' });
        return true;
      }
    }
    if (d.modelTest || d.mcpTest) {
      b.disabled = true;
      toast('正在测试连接…');
      try {
        const result = await call(d.modelTest ? 'model.test' : 'mcp.test', { id: d.modelTest || d.mcpTest });
        toast('连接成功' + (typeof result === 'string' ? '：' + result : ''));
      } catch {
      } finally {
        b.disabled = false;
      }
      return true;
    }
    return false;
  }

  function renderSettings(toolsRenderer) {
    const state = getState();
    renderConfigCards(
      'model-list',
      'data-model-card',
      state.settings.models,
      (m) =>
        `<article class="config-card" data-model-card="${esc(m.id)}"><div class="config-top"><h3>${esc(m.name)}</h3><span class="badge">OpenAI 兼容</span></div><p>${esc(m.model)}</p><div class="meta">${esc(m.baseURL)}<br>上下文 · ${esc(formatTokens(m.contextWindow || DEFAULT_CONTEXT_WINDOW))}${m.reasoningEffort ? ` · 推理 · ${esc(m.reasoningEffort)}` : ''} · API Key · ${m.hasKey ? '••••••••' : '未设置'}</div><div class="config-actions"><button data-model-edit="${esc(m.id)}">编辑</button><button data-model-test="${esc(m.id)}">测试连接</button><button data-model-remove="${esc(m.id)}">移除</button></div></article>`,
      '还没有模型连接<br>添加 Base URL、API Key 和模型 ID，即可开始。',
    );
    $('builtin-skills').innerHTML = (state.builtinSkills ?? [])
      .map((skill) => {
        const server = state.settings.mcp.find((item) => item.id === skill.serviceId);
        const status = builtinSkillStatus(skill, state.settings.mcp) || state.mcp.find((item) => item.id === skill.serviceId)?.status || '未连接';
        return `<article class="config-card"><div class="config-top"><h3>${esc(skill.name)}</h3><span class="badge">内置</span></div><p>${esc(skill.description ?? '')}</p><div class="meta">${esc(status)}</div><div class="config-actions"><button type="button" data-skill-directory="${esc(skill.id)}" data-skill-source="builtin" title="打开技能目录">查看</button>${server ? `<button type="button" data-skill-service="${esc(server.id)}" ${state.running ? 'disabled' : ''}>配置 ${esc(server.name)}</button>` : ''}</div></article>`;
      })
      .join('');
    $('imported-skills').innerHTML = state.settings.skills
      .map((s) => {
        const issue = Object.hasOwn(state.skillMigrationIssues ?? {}, s.id) ? state.skillMigrationIssues[s.id] : '';
        const refreshBtn = s.sourceDirectory
          ? `<button type="button" data-skill-refresh="${esc(s.id)}" title="${esc('从源目录同步：' + s.sourceDirectory)}" ${state.running ? 'disabled' : ''}>更新</button>`
          : '';
        return `<article class="config-card"><div class="config-top"><h3>${esc(s.name)}</h3><span class="badge">${s.enabled ? '已启用' : '已停用'}</span></div><p>${esc(s.description)}</p>${issue ? `<div class="meta">${esc(issue)}</div>` : ''}<div class="config-actions"><button type="button" data-skill-directory="${esc(s.id)}" title="打开技能目录">查看</button>${refreshBtn}<button data-skill-toggle="${esc(s.id)}" data-enabled="${!s.enabled}">${s.enabled ? '停用' : '启用'}</button><button data-skill-remove="${esc(s.id)}">移除</button></div></article>`;
      })
      .join('');
    renderConfigCards(
      'mcp-list',
      'data-mcp-card',
      state.settings.mcp,
      (m) => {
        const status = state.mcp.find((x) => x.id === m.id);
        const builtin = m.type === 'builtin';
        const busy = !!state.running;
        const tools = status?.tools ?? [];
        const classifications = [
          ['unknown', '未确认'],
          ['readonly', '只读'],
          ['side_effect', '有副作用'],
        ];
        const classificationControls = builtin
          ? ''
          : `<p class="field-hint">只读分类由你确认；服务声明仅供参考。工具定义变化后需重新确认。</p><div class="config-actions">${classifications.map(([value, label]) => `<button data-mcp-classify="${esc(m.id)}" data-classification="${value}" data-all="true" data-tool-snapshot="${esc(JSON.stringify(tools.map((t) => ({ name: t.name, fingerprint: t.fingerprint }))))}" ${busy ? 'disabled' : ''}>全部设为${label}</button>`).join('')}</div>${tools.map((t) => `<div class="meta"><strong>${esc(t.name)}</strong> · ${esc(classifications.find(([v]) => v === t.classification)?.[1] || '未确认')}${t.readOnlyHint === true ? ' · 服务声明只读' : ''}<p>${esc(t.description || '')}</p><div class="config-actions">${classifications.map(([value, label]) => `<button data-mcp-classify="${esc(m.id)}" data-tool-name="${esc(t.name)}" data-fingerprint="${esc(t.fingerprint)}" data-classification="${value}" aria-pressed="${t.classification === value}" ${busy ? 'disabled' : ''}>${label}</button>`).join('')}</div></div>`).join('')}`;
        const id = esc(m.id);
        const disabled = busy ? 'disabled' : '';
        const credential = m.package?.credentialLabel;
        const source = m.package ? '内置 MCP' : builtin ? '内置 · Filesystem' : m.type === 'stdio' ? '本地 stdio' : 'Streamable HTTP';
        const endpoint = m.package ? '' : builtin ? m.directory : m.command || m.url;
        const description = m.package?.description ?? (builtin ? 'AI 仅可在此工作目录内读取和写入文件，无需 API Key。' : '');
        let configure = '';
        if (m.package) {
          if (credential) configure = `<button data-builtin-credential-edit="${id}" ${disabled}>配置令牌</button>`;
        } else if (builtin) {
          configure = `<button data-filesystem-choose ${disabled}>选择目录</button><button data-filesystem-open>打开目录</button>`;
        } else {
          configure = `<button data-mcp-edit="${id}" ${disabled}>编辑</button>`;
        }
        return `<article class="config-card mcp-card" data-mcp-card="${id}">
        <div class="config-top">
          <h3>${esc(m.name)}</h3>
          <span class="badge">${source}</span>
          <div class="mcp-summary">
            <span>${m.enabled ? esc(status?.status || '未连接') : '已停用'} · ${tools.length} 个工具</span>
            ${credential ? `<span>${esc(credential)} · ${m.hasSecrets ? '已保存' : '未设置'}</span>` : !builtin ? `<span>敏感配置 · ${m.hasSecrets ? '••••••••' : '未设置'}</span>` : ''}
          </div>
        </div>
        ${endpoint ? `<div class="meta">${esc(endpoint)}</div>` : ''}
        ${description ? `<p class="mcp-description">${esc(description)}</p>` : ''}
        <div class="mcp-card-footer">
          ${tools.length ? `<details><summary>查看工具</summary>${classificationControls || `<p>${tools.map((t) => esc(t.name)).join(' / ')}</p>`}</details>` : ''}
          <div class="config-actions">
            ${configure}
            <button data-mcp-test="${id}" ${disabled}>测试连接</button>
            <button data-mcp-toggle="${id}" data-enabled="${!m.enabled}" ${busy || (credential && !m.hasSecrets) ? 'disabled' : ''}>${m.enabled ? '停用' : '启用'}</button>
            ${builtin || m.package ? '' : `<button data-mcp-remove="${id}" ${disabled}>移除</button>`}
          </div>
        </div>
      </article>`;
      },
      '连接你的工具与服务<br>支持本地 stdio 和远程 Streamable HTTP。',
    );
    toolsRenderer();
  }

  return {
    closeCredentialEditor,
    closeCredentialEditors,
    confirmSettingsChange,
    editModel,
    editMCP,
    editBuiltinCredential,
    renderSettings,
    renderSearchEngine,
    renderSearchProvider,
    renderModalPrefs,
    renderAutofillAndDownloadPrefs,
    refreshAutofillCount,
    loadPasswords,
    handleClick,
    closeSearchEnginePicker: () => searchEnginePicker.close(),
    closeSearchProviderPicker: () => {
      searchProviderPicker.close();
      credentialMenu.close();
    },
  };
}
