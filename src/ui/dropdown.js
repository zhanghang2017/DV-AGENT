import {icon} from './icons.js';

/**
 * Binds accessible dropdown menu behavior (mouse, keyboard, outside click/focus,
 * and programmatic value sync) to a trigger button and menu pair.
 */
export function bindDropdown(button, menu, select, {attribute = 'value', signal} = {}) {
  let options = [...menu.querySelectorAll('[role=menuitemradio]')];
  let open = false;

  function refresh() {
    options = [...menu.querySelectorAll('[role=menuitemradio]')];
  }

  function close(focus = false) {
    if (!open) return;
    open = false;
    menu.hidden = true;
    button.setAttribute('aria-expanded', 'false');
    if (focus) button.focus();
  }

  function apply(option) {
    button.querySelector('.source-label').textContent = option.querySelector('.source-label').textContent;
    for (const item of options) {
      const selected = item === option;
      item.setAttribute('aria-checked', String(selected));
      item.querySelector('.source-check').innerHTML = selected ? icon('check') : '';
    }
  }

  function show(edge) {
    refresh();
    open = true;
    menu.hidden = false;
    button.setAttribute('aria-expanded', 'true');
    (edge === 'first' ? options[0] : edge === 'last' ? options.at(-1) : options.find(o => o.getAttribute('aria-checked') === 'true') ?? options[0])?.focus();
  }

  button.onclick = () => (open ? close() : show());
  button.onkeydown = event => {
    if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
      event.preventDefault();
      show(event.key === 'ArrowDown' ? 'first' : 'last');
    }
  };

  menu.onclick = event => {
    const option = event.target.closest('[role=menuitemradio]');
    if (!option || !menu.contains(option)) return;
    apply(option);
    close(true);
    select(option);
  };

  menu.onkeydown = event => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close(true);
    } else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const index = options.indexOf(document.activeElement);
      options[event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 : (index + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length]?.focus();
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      document.activeElement?.click();
    } else if (event.key === 'Tab') {
      close();
    }
  };

  document.addEventListener('pointerdown', event => {
    if (open && !menu.contains(event.target) && !button.contains(event.target)) close();
  }, {signal});
  document.addEventListener('focusin', event => {
    if (open && !menu.contains(event.target) && !button.contains(event.target)) close();
  }, {signal});

  return {
    close,
    refresh,
    setValue(value, notify = false) {
      refresh();
      const option = options.find(item => item.dataset[attribute] === value) ?? options[0];
      if (!option) return;
      apply(option);
      if (notify) select(option);
    }
  };
}
