import {icon} from './icons.js';

export function createRecordMenu(menu) {
  let trigger;

  function close(restoreFocus = false) {
    if (!trigger) return;
    const anchor = trigger;
    trigger = null;
    menu.hidePopover();
    anchor.setAttribute('aria-expanded', 'false');
    if (restoreFocus && anchor.isConnected) anchor.focus();
  }

  function open(anchor, items, {label = '记录操作', edge = 'first'} = {}) {
    if (trigger !== anchor) {
      close();
      trigger = anchor;
      trigger.setAttribute('aria-expanded', 'true');
      menu.showPopover();
    }
    menu.setAttribute('aria-label', label);
    const buttons = items.map(({text, action, current, keepOpen, iconName, danger}) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.tabIndex = -1;
      button.setAttribute('role', current === undefined ? 'menuitem' : 'menuitemradio');
      if (current !== undefined) button.setAttribute('aria-checked', String(current));
      if (iconName) button.innerHTML = icon(iconName);
      if (danger) button.classList.add('menu-danger');
      button.append(text);
      button.onclick = () => {
        if (!keepOpen) close(true);
        action();
      };
      return button;
    });
    menu.replaceChildren(...buttons);
    const rect = anchor.getBoundingClientRect();
    const left = Math.max(8, Math.min(innerWidth - menu.offsetWidth - 8, rect.right - menu.offsetWidth));
    const below = rect.bottom + 4;
    const above = rect.top - menu.offsetHeight - 4;
    const top = below + menu.offsetHeight <= innerHeight - 8 ? below : Math.max(8, above);
    Object.assign(menu.style, {left: `${left}px`, top: `${top}px`});
    const first = edge === 'last' ? buttons.at(-1) : buttons.find(button => button.getAttribute('aria-checked') === 'true') ?? buttons[0];
    first?.focus();
  }

  menu.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close(true);
      return;
    }
    if (event.key === 'Tab') {
      close(true);
      return;
    }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const buttons = [...menu.querySelectorAll('button')];
    const index = buttons.indexOf(document.activeElement);
    const step = event.key === 'ArrowDown' ? 1 : -1;
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : (index + step + buttons.length) % buttons.length;
    buttons[next]?.focus();
  });

  function dismissOutside(event) {
    if (trigger && !menu.contains(event.target) && !trigger.contains(event.target)) close();
  }
  document.addEventListener('pointerdown', dismissOutside);
  document.addEventListener('focusin', dismissOutside);
  document.addEventListener('scroll', event => {
    if (trigger && !menu.contains(event.target)) close(menu.contains(document.activeElement));
  }, true);
  window.addEventListener('resize', () => close(menu.contains(document.activeElement)));

  return {
    open, close,
    toggle(anchor, items, options) {
      if (trigger === anchor && !options?.edge) close(true);
      else open(anchor, items, options);
    },
    sync() {
      if (trigger && !trigger.getClientRects().length) close();
    }
  };
}

export function createNameEditor(form) {
  const input = form.elements.name;
  const error = form.querySelector('[role=alert]');
  const saveButton = form.querySelector('[type=submit]');
  const cancelButton = form.querySelector('[type=button]');
  let edit;

  function close(restoreFocus = false) {
    if (!edit) return;
    const {focusTarget} = edit;
    edit = null;
    form.remove();
    if (restoreFocus) focusTarget()?.focus();
  }

  function sync(restoreFocus = false) {
    if (!edit) return;
    const host = edit.locate();
    if (!host) {
      close();
      return;
    }
    if (form.parentElement !== host) host.prepend(form);
    if (restoreFocus) input.focus({preventScroll: true});
  }

  function showError(message) {
    error.textContent = message;
    error.hidden = !message;
    if (message) input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
  }

  cancelButton.onclick = () => close(true);
  input.oninput = () => showError('');
  form.onkeydown = event => {
    if (event.isComposing) return;
    if (event.key === 'Enter' && event.target === input) {
      event.preventDefault();
      form.requestSubmit(saveButton);
      return;
    }
    if (event.key === 'Escape' && !edit?.pending) {
      event.preventDefault();
      event.stopPropagation();
      close(true);
    }
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (!edit || edit.pending) return;
    const current = edit;
    const name = input.value.trim();
    if (!name) {
      showError('请输入名称');
      input.focus();
      return;
    }
    current.pending = saveButton.disabled = cancelButton.disabled = input.readOnly = true;
    try {
      await current.save(name);
      if (edit === current) close(true);
    } catch (failure) {
      if (edit === current) {
        showError(failure.message.replace(/^Error invoking remote method '[^']+': Error: /, ''));
        input.focus();
      }
    } finally {
      if (!edit || edit === current) current.pending = saveButton.disabled = cancelButton.disabled = input.readOnly = false;
    }
  };

  return {
    close, sync,
    isFocused: () => form.contains(document.activeElement),
    open(options) {
      if (edit?.pending) return;
      close();
      edit = options;
      input.value = options.name;
      input.maxLength = options.maxLength;
      input.setAttribute('aria-label', options.label);
      input.placeholder = options.label;
      saveButton.textContent = options.creating ? '创建' : '保存';
      showError('');
      saveButton.disabled = cancelButton.disabled = input.readOnly = false;
      sync();
      input.focus();
      input.select();
    }
  };
}
