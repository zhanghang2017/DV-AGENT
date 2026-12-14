import {icon} from './icons.js';

export function skillQuery(text, start, end = start) {
  if (start !== text.length || end !== start) return null;
  const match = /^[ \t]*\/([^\s/\\:?#]*)$/u.exec(text);
  return match?.[0] === text ? match[1].toLowerCase() : null;
}

export function builtinSkillStatus(skill,servers){
  const service=servers.find(item=>item.id===skill.serviceId);
  if(skill.error)return skill.error;
  if(skill.requiresCredentials&&!service?.hasSecrets)return '未配置令牌';
  return skill.serviceId&&!service?.enabled?'已停用':'';
}

export function matchingSkills(settings, query) {
  const imported = settings.skills.filter(skill => skill.enabled);
  const nameCounts = new Map();
  for (const skill of imported) {
    const name = skill.name.toLowerCase();
    nameCounts.set(name, (nameCounts.get(name) ?? 0) + 1);
  }
  const items = [...(settings.builtinSkills??[]).map(skill => ({
    id: skill.id,
    name: skill.name,
    command: skill.command,
    description: skill.description,
    source: '内置',
    status: builtinSkillStatus(skill,settings.mcp),
  })), ...imported.map(skill => ({
    id: skill.id, name: skill.name, description: skill.description, source: '本地',
    status: nameCounts.get(skill.name.toLowerCase()) > 1 ? skill.directory : '',
  }))];
  return items.filter(item => [item.name, item.command, item.description].some(value =>
    value?.toLowerCase().includes(query)
  ));
}

export function createSkillPicker({input, popup, list, notice, getSettings, getOptions=matchingSkills, onSelect, onVisibilityChange}) {
  let options = [], optionNodes = [], active = 0, forcedQuery = null;
  let composing = false;
  const isOpen = () => !popup.hidden;
  const query = () => forcedQuery ?? skillQuery(input.value, input.selectionStart, input.selectionEnd);

  function close() {
    forcedQuery = null;
    if (!isOpen()) return;
    popup.hidden = true;
    input.setAttribute('aria-expanded','false');
    input.removeAttribute('aria-activedescendant');
    notice.textContent = '';
    onVisibilityChange();
  }

  function highlight(index, scroll = false) {
    active = index;
    for (const [position, option] of optionNodes.entries()) {
      option.setAttribute('aria-selected', String(position === active));
    }
    const option = optionNodes[active];
    if (option) {
      input.setAttribute('aria-activedescendant', option.id);
      if (scroll) option.scrollIntoView({block: 'nearest'});
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  function select(item) {
    if (!item || item.disabled || query() === null || !isOpen()) return;
    close();
    onSelect(item);
    input.focus();
  }

  function update() {
    const value = query(), settings = getSettings();
    if (composing || value === null || !settings || input.disabled) {
      close();
      return;
    }
    const wasOpen = isOpen(), previous = wasOpen ? options[active] : null;
    options = getOptions(settings, value);
    optionNodes = options.map((item, index) => {
      const option = document.createElement('div');
      option.id = 'skill-option-' + index;
      option.className = 'skill-option';
      option.setAttribute('role', 'option');
      if(item.disabled)option.setAttribute('aria-disabled','true');
      if(item.kind)option.dataset.kind=item.kind;
      const description=[item.description,item.status].filter(Boolean).join(' · ');
      option.setAttribute('aria-label',[item.name,description,item.current?'当前模式':''].filter(Boolean).join('，'));
      option.title=[item.name,item.command,description,item.source].filter(Boolean).join(' · ');
      const symbol=document.createElement('span');
      symbol.className='skill-option-icon';symbol.setAttribute('aria-hidden','true');
      symbol.innerHTML=icon(item.icon??'skill');
      const title = document.createElement('span');
      title.className = 'skill-option-title';
      title.textContent = item.name;
      const source = document.createElement('span');
      source.className = 'skill-option-check';
      source.setAttribute('aria-hidden','true');
      source.innerHTML=item.current?icon('check'):'';
      const detail = document.createElement('span');
      detail.className = 'skill-option-detail';
      detail.textContent = description;
      option.append(symbol,title,detail,source);
      option.addEventListener('mousedown', event => event.preventDefault());
      option.addEventListener('click', () => select(item));
      return option;
    });
    const children=[];
    let category;
    options.forEach((item,index)=>{
      if(item.category&&item.category!==category){
        category=item.category;
        const heading=document.createElement('div');
        heading.className='slash-category';heading.setAttribute('role','presentation');heading.textContent=category;
        children.push(heading);
      }
      children.push(optionNodes[index]);
    });
    list.replaceChildren(...children);
    popup.hidden = false;
    input.setAttribute('aria-expanded','true');
    notice.textContent = options.length ? '↑↓ 选择 · Enter 确认' : '没有匹配项';
    highlight(Math.max(0, options.findIndex(item => item.id === previous?.id && item.source === previous?.source)));
    if (!wasOpen) onVisibilityChange();
  }

  input.addEventListener('compositionstart', () => { composing = true; close(); });
  input.addEventListener('input', () => { forcedQuery = null; });
  input.addEventListener('compositionend', () => { composing = false; update(); });
  input.addEventListener('blur', close);
  input.addEventListener('click', () => { if (isOpen() && query() === null) close(); });
  document.addEventListener('pointerdown', event => {
    if (event.target !== input && !popup.contains(event.target)) close();
  });

  return {
    isOpen, close, update,
    show(value='') { input.focus();forcedQuery=value;update(); },
    handleKey(event) {
      if (composing || event.isComposing || event.keyCode === 229) return true;
      if (!isOpen()) return false;
      if (event.key === 'Tab') {
        const item = options[active];
        if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey || !item || query() === null) {
          close();
          return false;
        }
        event.preventDefault();
        event.stopPropagation();
        select(item);
        return true;
      }
      if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) || (event.key === 'Enter' && event.shiftKey)) {
        close();
        return false;
      }
      if (!['Escape', 'Enter', 'ArrowDown', 'ArrowUp'].includes(event.key)) return false;
      event.preventDefault();
      event.stopPropagation();
      if (event.key === 'Escape') close();
      if (event.key === 'Enter') select(options[active]);
      if (options.length && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
        const step = event.key === 'ArrowDown' ? 1 : -1;
        highlight((active + step + options.length) % options.length, true);
      }
      return true;
    },
  };
}
