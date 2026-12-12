const list = document.getElementById('sessions');
const refresh = document.getElementById('refresh');
const notice = document.getElementById('notice');
const days = document.getElementById('days');
const daysKey = 'agy-sync.days';
let busy = false;
try {
  days.value = localStorage.getItem(daysKey) ?? days.defaultValue;
  if (!days.validity.valid) days.value = days.defaultValue;
} catch { /* 宿主禁用本地存储时，仍可在本页修改天数。 */ }
let currentDays = days.valueAsNumber;

// 插件嵌在右侧面板内，视口宽度不包含宿主的左侧栏。
function fitScreen() {
  document.documentElement.style.setProperty('--half-screen', window.screen.width / 2 + 'px');
}
fitScreen();
window.addEventListener('resize', fitScreen);

function setBusy(on) {
  busy = on;
  refresh.disabled = days.disabled = on;
  for (const button of list.querySelectorAll('button')) button.disabled = on;
}

async function request(action, data = {}) {
  const fetchAPI = window.sidecar?.fetch || window.fetch.bind(window);
  const response = await fetchAPI('/api/' + action, { method: 'POST', body: JSON.stringify(data) });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '请求失败，请重试。');
  return result;
}

function add(parent, tag, text, className) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  parent.append(el);
  return el;
}

const order = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });

function groupByDirectory(items) {
  const directories = new Map();
  for (const item of items) {
    const path = item.workspace;
    if (!directories.has(path)) {
      const name = path ? path.split('/').pop() : '未指定目录';
      directories.set(path, { path, name, items: [] });
    }
    directories.get(path).items.push(item);
  }
  // 后端已按更新时间倒序返回，分组时保留组内顺序。
  return [...directories.values()].sort((a, b) =>
    Number(!a.path) - Number(!b.path) || order.compare(a.name, b.name) || order.compare(a.path, b.path));
}

function directory({ path, name, items }) {
  const section = document.createElement('section');
  const bar = add(section, 'div', '', 'directory');
  const icon = add(bar, 'span', '', 'folder');
  icon.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 18V6a2 2 0 0 1 2-2h5l3 3h6a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/></svg>';
  add(bar, 'h2', name).title = path;
  if (path) add(bar, 'span', path, 'path').title = path;
  const candidate = items.find(item => item.canCreate && !item.copied);
  if (candidate) {
    const create = add(bar, 'button', '创建', 'action create');
    create.title = '在 App 中为「' + path + '」创建项目';
    create.setAttribute('aria-label', '创建项目 ' + name);
    const message = add(section, 'div', '', 'message');
    message.setAttribute('role', 'status');
    create.onclick = async () => {
      if (busy) return;
      setBusy(true);
      message.textContent = '';
      create.textContent = '创建中…';
      try {
        const { id, target } = candidate;
        const { project, projectId } = await request('project', { id, target });
        for (const item of items) {
          if (item.canCreate && !item.copied) Object.assign(item, { project, projectId, canCreate: false });
        }
        sessions.replaceChildren(...items.map(row));
        create.remove();
      } catch (err) {
        message.textContent = err.message;
      } finally {
        create.textContent = '创建';
        setBusy(false);
      }
    };
  }
  const sessions = add(section, 'ul', '');
  sessions.setAttribute('aria-label', path || name);
  sessions.append(...items.map(row));
  return section;
}

function row(item) {
  const li = document.createElement('li');
  const info = add(li, 'div', '', 'info');
  const title = item.title || '未命名会话 · ' + item.id.slice(0, 8);
  const head = add(info, 'div', '', 'title');
  head.title = item.prompt ? title + ' | ' + item.prompt : title;
  add(head, 'span', title, 'name');
  if (item.prompt) {
    add(head, 'span', '|', 'separator');
    add(head, 'span', item.prompt, 'prompt');
  }
  if (item.active) add(head, 'span', '运行中', 'active');
  const message = add(info, 'div', '');
  message.setAttribute('role', 'status');
  const date = new Date(item.time);
  const time = add(li, 'time', date.toLocaleString('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
  }));
  time.title = date.toLocaleString('zh-CN');
  time.dateTime = date.toISOString();
  const btn = add(li, 'button', '', 'action');
  function update() {
    btn.textContent = item.visible ? '已同步 ↗' : item.copied ? '重新检查' : '同步';
    btn.classList.toggle('done', !!item.visible);
    btn.title = item.visible ? '打开 App 中的会话' : item.copied ? '重新核对 App 列表，不重复写入' :
      '同步到「' + item.project + '」，保留 CLI 原会话';
    btn.setAttribute('aria-label', btn.textContent + ' ' + title);
    if (item.copied && !item.visible) message.textContent = '副本已写入，尚未在 App 列表中确认。';
    else if (item.visible && !item.indexed) message.textContent = '已同步，左侧项目暂未收录；点击「已同步 ↗」打开会话即可显示。';
    else if (message.textContent.startsWith('副本') || message.textContent.startsWith('已同步，')) message.textContent = '';
    message.className = message.textContent ? 'message' : '';
  }
  update();
  btn.onclick = async () => {
    if (busy) return;
    if (item.visible) {
      if (window.sidecar?.ui?.toggleConversation) window.sidecar.ui.toggleConversation(item.target);
      return;
    }
    setBusy(true);
    message.textContent = '';
    btn.textContent = item.copied ? '检查中…' : '同步中…';
    try {
      Object.assign(item, await request('sync', { id: item.id, target: item.target }));
    } catch (err) {
      message.textContent = err.message;
    } finally {
      setBusy(false);
      update();
    }
  };
  return li;
}

async function load() {
  if (busy) return;
  setBusy(true);
  try {
    const { items, days: appliedDays } = await request('list', { days: currentDays });
    if ((appliedDays ?? 3) !== currentDays) {
      throw new Error('请重启 Antigravity 以启用自定义天数。');
    }
    list.replaceChildren(...groupByDirectory(items).map(directory));
    list.setAttribute('aria-label', `最近 ${currentDays} 天的 CLI 会话`);
    notice.textContent = items.length ? '' : `最近 ${currentDays} 天没有 CLI 会话。`;
  } catch (err) {
    list.replaceChildren();
    notice.textContent = err.message;
  } finally {
    setBusy(false);
  }
}

days.onchange = () => {
  if (!days.validity.valid) {
    days.value = currentDays;
    notice.textContent = `请输入 1 到 9999 之间的整数，当前仍显示最近 ${currentDays} 天。`;
    return;
  }
  currentDays = days.valueAsNumber;
  try { localStorage.setItem(daysKey, String(currentDays)); } catch { /* 仅本页生效 */ }
  load();
};
days.onkeydown = event => {
  if (event.key === 'Enter') days.blur();
  if (event.key === 'Escape') {
    days.value = currentDays;
    days.blur();
  }
};
refresh.onclick = load;
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) load();
});
load();
