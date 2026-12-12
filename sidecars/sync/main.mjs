import { execFile } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { setTimeout as wait } from 'node:timers/promises';
import { SidecarApp, Response } from 'sidecar_sdk';

const app = new SidecarApp();
const script = fileURLToPath(new URL('../../sessions.py', import.meta.url));
const read = name => readFileSync(new URL(name, import.meta.url), 'utf8');
app.page('/', () => read('index.html'));
for (const [name, contentType] of [['app.js', 'application/javascript'], ['styles.css', 'text/css']]) {
  app.api('/' + name, () => new Response(read(name), {
    contentType, headers: { 'Cache-Control': 'no-store' }
  }), 'GET');
}

const execute = promisify(execFile);
async function run(...args) {
  try {
    const { stdout } = await execute(process.env.AGY_SYNC_PYTHON || 'python',
      ['-B', '-X', 'utf8', script, ...args], { windowsHide: true, maxBuffer: 16 * 1024 * 1024 });
    return JSON.parse(stdout);
  } catch (err) {
    throw new Error(err.stderr?.trim() || '无法读取本机会话，请检查 Python 和插件安装。');
  }
}

async function host(method, body, signal) {
  const result = await fetch('http://' + process.env.ANTIGRAVITY_LS_ADDRESS + '/' + method, {
    method: 'POST', signal,
    headers: {
      'Content-Type': 'application/json', 'Connect-Protocol-Version': '1',
      'x-antigravity-csrf-token': process.env.ANTIGRAVITY_CSRF_TOKEN,
    },
    body: JSON.stringify(body)
  });
  if (!result.ok) throw new Error('App HTTP ' + result.status);
  return result.json();
}

async function visibleIds(signal) {
  const ids = new Set();
  const seen = new Set();
  let pageToken = '';
  do {
    if (seen.has(pageToken)) throw new Error('App 返回了重复的分页标记');
    seen.add(pageToken);
    const page = await host('product.v1.ConversationService/ListConversations',
      { pageSize: 100, pageToken, includeArchived: false }, signal);
    for (const c of page.conversations || []) {
      if (!c.metadata?.parentConversationId && !c.annotations?.archived) ids.add(c.id);
    }
    pageToken = page.nextPageToken;
  } while (pageToken);
  return ids;
}

const LS = 'exa.language_server_pb.LanguageServerService/';

// 侧栏只列出 App 索引库里已有记录的会话，需要让 App 加载一次副本才会生成记录。
async function nudge(target, signal, deep = false) {
  const body = { cascadeId: target };
  await host(LS + 'LoadTrajectory', body, signal).catch(() => {});
  if (deep) await host(LS + 'GetCascadeTrajectory', body, signal).catch(() => {});
}

async function list({ days = 3 } = {}) {
  if (!Number.isInteger(days) || days < 1 || days > 9999) {
    throw new Error('请输入 1 到 9999 之间的整数天数。');
  }
  const items = await run('--days', String(days));
  if (items.some(item => item.copied)) {
    const visible = await visibleIds(AbortSignal.timeout(4000)).catch(() => new Set());
    for (const item of items) {
      item.visible = item.copied && visible.has(item.target);
      if (item.visible && !item.indexed) nudge(item.target, AbortSignal.timeout(4000), true);
    }
  }
  return { items, days };
}

async function sync(id, target) {
  const item = await run('--sync', id, target);
  const signal = AbortSignal.timeout(12000);
  let visible = false;
  let indexed = !!item.indexed;
  try {
    await nudge(item.target, signal);
    for (const delay of [250, 600, 1200, 2000, 3000]) {
      await wait(delay, undefined, { signal });
      visible = (await visibleIds(signal)).has(item.target);
      if (visible) {
        indexed = !!(await run('--one', id))[0]?.indexed;
        if (indexed) break;
      }
      await nudge(item.target, signal, delay >= 1200);
    }
  } catch { /* App 离线时保留已写入的副本，允许再次核对。 */ }
  return { ...item, visible, indexed };
}

async function createProject(id, target) {
  const item = await run('--create-project', id, target);
  await host(LS + 'ListProjects', {}, AbortSignal.timeout(3000)).catch(() => {});
  return item;
}

const pending = new Map();
app.api('/api/list', list);
app.api('/api/project', ({ id, target }) => {
  if (![id, target].every(v => typeof v === 'string' && /^[0-9a-f-]{36}$/.test(v))) {
    throw new Error('请从列表选择要创建项目的会话');
  }
  return createProject(id, target);
});
app.api('/api/sync', ({ id, target }) => {
  if (![id, target].every(v => typeof v === 'string' && /^[0-9a-f-]{36}$/.test(v))) {
    throw new Error('请从列表选择要同步的会话');
  }
  if (!pending.has(target)) {
    pending.set(target, sync(id, target).finally(() => pending.delete(target)));
  }
  return pending.get(target);
});
await app.run();
