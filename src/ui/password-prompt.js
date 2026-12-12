import {mountIcons} from './icons.js';

mountIcons();
const api = window.agentBrowser;
const originEl = document.getElementById('pw-origin');
const userEl = document.getElementById('pw-username');
const passEl = document.getElementById('pw-password');
const titleEl = document.getElementById('pw-title');
const saveEl = document.getElementById('pw-save');
let currentOrigin = '';

api.onEvent((event) => {
  if (event.type === 'password-prompt-data') {
    currentOrigin = event.origin || '';
    originEl.textContent = currentOrigin;
    originEl.title = currentOrigin;
    userEl.value = event.username || '';
    passEl.value = event.password || '';
    titleEl.textContent = event.isUpdate ? '要更新已保存的密码吗？' : '要保存此密码吗？';
    saveEl.textContent = event.isUpdate ? '更新' : '保存';
  }
});

document.getElementById('pw-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  if (!currentOrigin || !passEl.value) return;
  await api.invoke('login.save', { origin: currentOrigin, username: userEl.value, password: passEl.value });
  await api.invoke('login.prompt.close');
});

document.getElementById('pw-never').addEventListener('click', async () => {
  if (currentOrigin) await api.invoke('login.neverSave', { origin: currentOrigin });
  await api.invoke('login.prompt.close');
});

document.getElementById('pw-dismiss').addEventListener('click', () => void api.invoke('login.prompt.close'));
document.getElementById('pw-close').addEventListener('click', () => void api.invoke('login.prompt.close'));
window.addEventListener('keydown', (e) => { if (e.key === 'Escape') void api.invoke('login.prompt.close'); });
