import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import test from 'node:test';

const root = path.resolve(import.meta.dirname, '..');
const source = name => fs.readFileSync(path.join(root, 'app/static/js', name), 'utf8');
function fixture(config = {}, origin = 'https://vision.example.com') {
  const listeners = new Map();
  const elements = new Map();
  const document = {
    addEventListener(name, fn) { listeners.set(name, fn); },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, { value: '', innerHTML: '', textContent: '', hidden: false, appendChild() {} });
      return elements.get(id);
    },
    createElement() { return { className: '', textContent: '', remove() {} }; },
    body: { appendChild() {} },
    querySelectorAll() { return []; },
  };
  const window = { APP_CONFIG: config, location: new URL(origin) };
  const context = vm.createContext({window, document, URL, URLSearchParams, console, setTimeout, clearTimeout});
  vm.runInContext(source('base.js'), context);
  function dispatch(action, args = '[]', options = {}) {
    const attrs = {'data-app-click': action, 'data-app-change': action, 'data-app-args': args};
    const element = {disabled: !!options.disabled, dataset: {appElement: options.element ? 'true' : 'false'},
      getAttribute: key => attrs[key] ?? null};
    listeners.get(options.event || 'click')({target: {closest: () => element}});
    return element;
  }
  return {window, context, document, elements, dispatch};
}
const decode = text => text.replace(/&quot;/g, '"').replace(/&#39;/g, "'")
  .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
function actions(html) {
  return [...html.matchAll(/data-app-click="([^"]+)" data-app-args="([^"]*)"/g)]
    .map(match => [match[1], decode(match[2])]);
}

test('public sockets use the exact page origin and never a token query or :8001', () => {
  const {window} = fixture({wsPublicBase: 'wss://vision.example.com/', wsPort: 8001, wsTokenQueryEnabled: true});
  for (const route of ['office','screening','flow','big-screen']) {
    assert.equal(window.AppUtils.buildWsUrl(`/ws/${route}`, 'private-token'), `wss://vision.example.com/ws/${route}`);
  }
});
test('foreign public origin and insecure public base fail rather than falling back', () => {
  for (const wsPublicBase of ['wss://other.example.com', 'ws://vision.example.com', 'https://vision.example.com']) {
    const {window} = fixture({wsPublicBase});
    assert.throws(() => window.AppUtils.buildWsUrl('/ws/office', 'token'), /page origin/);
  }
});
test('local port fallback handles IPv6 and only explicitly enabled query tokens', () => {
  for (const enabled of [false, true]) {
    const {window} = fixture({wsPort: 8001, wsTokenQueryEnabled: enabled}, 'http://[::1]:8000');
    assert.equal(window.AppUtils.buildWsUrl('/ws/office', 'a&b'),
      `ws://[::1]:8001/ws/office${enabled ? '?token=a%26b' : ''}`);
  }
});
test('delegation passes scalar JSON and original file input without evaluating code', () => {
  const f = fixture(); const seen = [];
  f.window.Workbench = {previewImage: (...args) => seen.push(args), onAgentImageSelect: el => seen.push(el)};
  const args = ['/api/files/a.jpg', `引号"' <tag> & Unicode 🚨`];
  f.dispatch('Workbench.previewImage', JSON.stringify(args));
  assert.deepEqual(seen[0], args);
  const el = f.dispatch('Workbench.onAgentImageSelect', '[]', {event: 'change', element: true});
  assert.equal(seen[1], el);
});
test('unknown/prototype actions, invalid arguments and disabled controls cannot dispatch', () => {
  const f = fixture(); let calls = 0;
  f.window.Workbench = {askAgent: () => calls++, eval: () => calls++, onAgentImageSelect: () => calls++};
  for (const action of ['__proto__.askAgent','constructor.askAgent','Workbench.eval','Workbench.askAgent.call']) f.dispatch(action);
  for (const args of ['{}','[{}]','[null]','[1,2,3,4,5]','invalid']) f.dispatch('Workbench.askAgent', args);
  f.dispatch('Workbench.askAgent', '[]', {disabled: true});
  f.dispatch('Workbench.onAgentImageSelect', '[1]', {event: 'change', element: true});
  assert.equal(calls, 0);
});
test('generated admin controls preserve exact escaped username/id/status arguments', async () => {
  const f = fixture();
  const username = `a"' <b> & 字`;
  f.window.AppUtils.apiFetch = async () => ({users: [{id: 7, username, enabled: true, is_current: false, role_label:'关员'}]});
  vm.runInContext(source('admin.js'), f.context);
  await f.window.AdminApp.loadUsers();
  const bindings = actions(f.document.getElementById('usersTableBody').innerHTML);
  assert.equal(bindings.length, 2);
  const seen = [];
  f.window.AdminApp.resetPassword = (...a) => seen.push(a);
  f.window.AdminApp.toggleUserStatus = (...a) => seen.push(a);
  for (const [action,args] of bindings) f.dispatch(action,args);
  assert.deepEqual(seen, [[7,username],[7,false]]);
});
test('generated workbench summary/history controls survive CSP with exact JSON arguments', async () => {
  const f = fixture(); const caption = `图"' <b> & 🚨`;
  const item = {id: 42, annotated_url:'/api/files/cap.jpg', item_label:caption, status:'hit'};
  f.window.AppUtils.apiFetch = async url => url.includes('recent-hits') ? {items:[item]} : {items:[item],tasks:[]};
  vm.runInContext(source('workbench.js'), f.context);
  await f.window.Workbench.loadHome();
  await f.window.Workbench.loadHistory();
  const html = [...f.elements.values()].map(x => x.innerHTML).join('\n');
  const bindings = actions(html);
  const seen = [];
  for (const name of ['previewImage','switchTab','pushToOffice']) f.window.Workbench[name] = (...a) => seen.push([name,...a]);
  for (const [action,args] of bindings) f.dispatch(action,args);
  assert.ok(seen.some(a => a[0] === 'previewImage' && a[2] === caption));
  assert.ok(seen.some(a => a[0] === 'switchTab' && a[1] === 'history'));
  assert.ok(seen.some(a => a[0] === 'pushToOffice' && a[1] === 42));
});

function loadWorkbenchWith(apiFetch) {
  const f = fixture();
  f.window.AppUtils.apiFetch = apiFetch;
  vm.runInContext(source('workbench.js'), f.context);
  return f;
}

function historyItem(status = 'miss', id = 1) {
  return {id, status, task_type: 'static_image', task_type_label: '静态图片', item_label: `item-${id}`};
}

test('history time filters send local second timestamps, including one-sided ranges', async () => {
  const urls = [];
  const f = loadWorkbenchWith(async url => {
    urls.push(url);
    return {items: [], tasks: []};
  });
  f.document.getElementById('histStartTime').value = '2026-12-18T09:05';
  f.document.getElementById('histEndTime').value = '2026-12-19T17:40';
  await f.window.Workbench.loadHistory();
  let query = new URL(urls.at(-1), 'https://vision.example.com');
  assert.equal(query.searchParams.get('start_ts'), String(Math.floor(new Date('2026-12-18T09:05').getTime() / 1000)));
  assert.equal(query.searchParams.get('end_ts'), String(Math.floor(new Date('2026-12-19T17:40').getTime() / 1000)));

  f.document.getElementById('histEndTime').value = '';
  await f.window.Workbench.loadHistory();
  query = new URL(urls.at(-1), 'https://vision.example.com');
  assert.ok(query.searchParams.has('start_ts'));
  assert.equal(query.searchParams.has('end_ts'), false);
});

test('history rejects invalid time ranges without replacing existing results', async () => {
  const urls = [];
  const f = loadWorkbenchWith(async url => { urls.push(url); return {items: [], tasks: []}; });
  const itemsBody = f.document.getElementById('historyItemsBody');
  itemsBody.innerHTML = '<tr><td>已有结果</td></tr>';
  f.document.getElementById('histStartTime').value = '2026-12-20T10:00';
  f.document.getElementById('histEndTime').value = '2026-12-20T09:00';
  await f.window.Workbench.loadHistory();
  assert.equal(urls.length, 0);
  assert.equal(itemsBody.innerHTML, '<tr><td>已有结果</td></tr>');
  assert.match(f.document.getElementById('historyLoadError').textContent, /开始时间不能晚于结束时间/);
});

test('reset history filters clears all controls and starts an unfiltered query', async () => {
  const urls = [];
  const f = loadWorkbenchWith(async url => { urls.push(url); return {items: [], tasks: []}; });
  for (const [id, value] of [['histTaskType', 'video_file'], ['histHitFilter', 'hit'], ['histStartTime', '2026-12-18T09:05'], ['histEndTime', '2026-12-18T10:05']]) {
    f.document.getElementById(id).value = value;
  }
  await f.window.Workbench.resetHistoryFilter();
  assert.equal(f.document.getElementById('histTaskType').value, '');
  assert.equal(f.document.getElementById('histHitFilter').value, '');
  assert.equal(f.document.getElementById('histStartTime').value, '');
  assert.equal(f.document.getElementById('histEndTime').value, '');
  const query = new URL(urls.at(-1), 'https://vision.example.com');
  assert.equal(query.search, '');
});

test('late history responses cannot replace a newer filter result', async () => {
  const requests = [];
  const f = loadWorkbenchWith(url => new Promise((resolve, reject) => requests.push({url, resolve, reject})));
  const first = f.window.Workbench.loadHistory();
  f.document.getElementById('histTaskType').value = 'video_file';
  const second = f.window.Workbench.loadHistory();
  requests[1].resolve({items: [historyItem('miss', 2)], tasks: []});
  await second;
  requests[0].resolve({items: [historyItem('hit', 1)], tasks: []});
  await first;
  assert.match(f.document.getElementById('historyItemsBody').innerHTML, /item-2/);
  assert.doesNotMatch(f.document.getElementById('historyItemsBody').innerHTML, /item-1/);
});

test('leaving history invalidates its response without clearing the page', async () => {
  const requests = [];
  const f = loadWorkbenchWith(url => new Promise((resolve, reject) => requests.push({url, resolve, reject})));
  const body = f.document.getElementById('historyItemsBody');
  body.innerHTML = '<tr><td>保留的旧结果</td></tr>';
  f.window.Workbench.switchTab('history');
  f.window.Workbench.switchTab('home');
  requests[0].resolve({items: [historyItem('hit', 9)], tasks: []});
  await Promise.resolve();
  assert.equal(body.innerHTML, '<tr><td>保留的旧结果</td></tr>');
  requests[1].resolve({items: []});
});

test('history failures show retry guidance and preserve stale results', async () => {
  const f = loadWorkbenchWith(async () => { throw new Error('服务暂时不可用'); });
  const body = f.document.getElementById('historyItemsBody');
  body.innerHTML = '<tr><td>可继续查看的旧结果</td></tr>';
  await f.window.Workbench.loadHistory();
  assert.equal(body.innerHTML, '<tr><td>可继续查看的旧结果</td></tr>');
  assert.match(f.document.getElementById('historyLoadError').textContent, /旧结果/);
  assert.match(f.document.getElementById('historyLoadError').textContent, /请点击“查询”重试/);
});

test('apiFetch preserves numeric HTTP status for auth and permission failures', async () => {
  const f = fixture();
  f.window.location = {
    origin: 'https://vision.example.com',
    protocol: 'https:',
    hostname: 'vision.example.com',
    href: 'https://vision.example.com/',
  };
  f.context.setTimeout = callback => { callback(); return 0; };
  f.context.clearTimeout = () => {};
  const response = status => ({
    status,
    ok: false,
    headers: { get: () => 'application/json' },
    async json() { return { detail: 'opaque server detail' }; },
  });
  f.context.fetch = async () => response(403);
  await assert.rejects(f.window.AppUtils.apiFetch('/api/screening/history'), err => err.status === 403);
  f.context.fetch = async () => response(401);
  await assert.rejects(f.window.AppUtils.apiFetch('/api/screening/history'), err => err.status === 401);
});

test('current 401/403 history failures clear results while stale responses stay blocked', async () => {
  for (const status of [401, 403]) {
    const requests = [];
    const f = loadWorkbenchWith(url => new Promise((resolve, reject) => requests.push({url, resolve, reject})));
    const body = f.document.getElementById('historyItemsBody');
    const tasks = f.document.getElementById('historyTasksBody');
    body.innerHTML = '<tr><td>账号A的旧结果</td></tr>';
    tasks.innerHTML = '<tr><td>账号A的旧任务</td></tr>';
    const first = f.window.Workbench.loadHistory();
    f.document.getElementById('histTaskType').value = 'video_file';
    const second = f.window.Workbench.loadHistory();
    const error = new Error(`status-${status}`);
    error.status = status;
    requests[1].reject(error);
    await second;
    assert.match(body.innerHTML, /已清除当前结果/);
    assert.match(tasks.innerHTML, /已清除当前结果/);
    assert.match(f.document.getElementById('historyLoadError').textContent, status === 401 ? /重新登录/ : /无权/);
    requests[0].resolve({items: [historyItem('hit', 99)], tasks: [{task_type_label: '旧任务'}]});
    await first;
    assert.doesNotMatch(body.innerHTML, /item-99/);
    assert.doesNotMatch(tasks.innerHTML, /旧任务/);
  }
});

test('stale history auth failures are ignored and cannot block the newer response', async () => {
  for (const status of [401, 403]) {
    const requests = [];
    const f = loadWorkbenchWith(url => new Promise((resolve, reject) => requests.push({url, resolve, reject})));
    const body = f.document.getElementById('historyItemsBody');
    const tasks = f.document.getElementById('historyTasksBody');
    body.innerHTML = '<tr><td>private-old-item</td></tr>';
    tasks.innerHTML = '<tr><td>private-old-task</td></tr>';
    const first = f.window.Workbench.loadHistory();
    f.document.getElementById('histTaskType').value = 'video_file';
    const second = f.window.Workbench.loadHistory();
    requests[0].reject(Object.assign(new Error('opaque detail'), {status}));
    await first;
    assert.match(body.innerHTML, /private-old-item/);
    assert.match(tasks.innerHTML, /private-old-task/);
    assert.equal(f.document.getElementById('historyLoadError').textContent, '');
    requests[1].resolve({items: [historyItem('hit', 88)], tasks: [{task_type_label: 'private-late-task'}]});
    await second;
    assert.match(body.innerHTML, /item-88/);
    assert.match(tasks.innerHTML, /private-late-task/);
    assert.doesNotMatch(body.innerHTML, /private-old-item/);
  }
});

test('unknown history item status is never presented as a miss', async () => {
  const f = loadWorkbenchWith(async () => ({items: [historyItem('unknown', 3)], tasks: []}));
  await f.window.Workbench.loadHistory();
  const html = f.document.getElementById('historyItemsBody').innerHTML;
  assert.match(html, /状态未知/);
  assert.doesNotMatch(html, />未命中</);
});

function historyTransportFixture() {
  const f = fixture();
  const requests = [], timers = new Map(), toasts = [];
  let timerId = 0;
  f.window.location = {href: '/workbench'};
  f.document.getElementById('globalToastBox').appendChild = element => toasts.push(element.textContent);
  f.context.fetch = (url, options) => new Promise((resolve, reject) => requests.push({url, options, resolve, reject}));
  f.context.setTimeout = (callback, ms) => {
    const id = ++timerId;
    timers.set(id, {callback, ms});
    return id;
  };
  f.context.clearTimeout = id => timers.delete(id);
  vm.runInContext(source('workbench.js'), f.context);
  const respond = (index, status, body) => requests[index].resolve(Response.json(body, {status}));
  const flush = ms => {
    for (const [id, timer] of [...timers]) {
      if (timer.ms === ms) {
        timers.delete(id);
        timer.callback();
      }
    }
  };
  return {...f, requests, timers, toasts, respond, flush};
}

test('real history transport ignores late 401/403/500 after a newer success', async () => {
  for (const status of [401, 403, 500]) {
    const f = historyTransportFixture();
    const first = f.window.Workbench.loadHistory();
    f.document.getElementById('histTaskType').value = 'video_file';
    const second = f.window.Workbench.loadHistory();
    f.respond(1, 200, {items: [historyItem('hit', 88)], tasks: [{task_type_label: 'current-task'}]});
    await second;
    const items = f.document.getElementById('historyItemsBody').innerHTML;
    const tasks = f.document.getElementById('historyTasksBody').innerHTML;
    f.respond(0, status, {detail: 'synthetic late failure'});
    await first;
    f.flush(600);
    assert.equal(f.window.location.href, '/workbench');
    assert.deepEqual(f.toasts, []);
    assert.equal(f.document.getElementById('historyLoadError').textContent, '');
    assert.equal(f.document.getElementById('historyItemsBody').innerHTML, items);
    assert.equal(f.document.getElementById('historyTasksBody').innerHTML, tasks);
    assert.match(items, /item-88/);
    assert.match(tasks, /current-task/);
    assert.deepEqual(Object.keys(f.requests[0].options), ['credentials']);
    assert.equal(f.requests[0].options.credentials, 'same-origin');
  }
});

test('real history transport keeps current 401 clearing and login fallback', async () => {
  const f = historyTransportFixture();
  f.document.getElementById('historyItemsBody').innerHTML = 'private-items';
  f.document.getElementById('historyTasksBody').innerHTML = 'private-tasks';
  const pending = f.window.Workbench.loadHistory();
  f.respond(0, 401, {detail: 'session expired'});
  await pending;
  assert.doesNotMatch(f.document.getElementById('historyItemsBody').innerHTML, /private-items/);
  assert.doesNotMatch(f.document.getElementById('historyTasksBody').innerHTML, /private-tasks/);
  assert.match(f.document.getElementById('historyLoadError').textContent, /已清除.*重新登录/);
  assert.equal(f.toasts.length, 1);
  assert.equal(f.window.location.href, '/workbench');
  f.flush(600);
  assert.equal(f.window.location.href, '/login');
});

test('real history transport keeps current 403 private clearing and 500 stale guidance', async () => {
  for (const status of [403, 500]) {
    const f = historyTransportFixture();
    f.document.getElementById('historyItemsBody').innerHTML = 'private-items';
    f.document.getElementById('historyTasksBody').innerHTML = 'private-tasks';
    const pending = f.window.Workbench.loadHistory();
    f.respond(0, status, {detail: 'synthetic current failure'});
    await pending;
    f.flush(600);
    assert.equal(f.window.location.href, '/workbench');
    const error = f.document.getElementById('historyLoadError').textContent;
    if (status === 403) {
      assert.doesNotMatch(f.document.getElementById('historyItemsBody').innerHTML, /private-items/);
      assert.doesNotMatch(f.document.getElementById('historyTasksBody').innerHTML, /private-tasks/);
      assert.match(error, /无权.*已清除/);
    } else {
      assert.equal(f.document.getElementById('historyItemsBody').innerHTML, 'private-items');
      assert.equal(f.document.getElementById('historyTasksBody').innerHTML, 'private-tasks');
      assert.match(error, /旧结果.*重试/);
    }
  }
});

test('history 401 delayed redirect rechecks ownership after a newer successful query', async () => {
  const f = historyTransportFixture();
  const first = f.window.Workbench.loadHistory();
  f.respond(0, 401, {detail: 'expired first request'});
  await first;
  assert.ok([...f.timers.values()].some(timer => timer.ms === 600), 'current failure scheduled login');
  const second = f.window.Workbench.loadHistory();
  f.respond(1, 200, {items: [historyItem('miss', 77)], tasks: []});
  await second;
  f.flush(600);
  assert.equal(f.window.location.href, '/workbench');
  assert.match(f.document.getElementById('historyItemsBody').innerHTML, /item-77/);
  assert.equal(f.document.getElementById('historyLoadError').textContent, '');
});

test('history invalidation while login is delayed never restores private results on failure', async () => {
  const f = historyTransportFixture();
  f.document.getElementById('historyItemsBody').innerHTML = 'private-before-401';
  const first = f.window.Workbench.loadHistory();
  f.respond(0, 401, {detail: 'expired first request'});
  await first;
  const reset = f.window.Workbench.resetHistoryFilter();
  f.respond(1, 500, {detail: 'no new valid data'});
  await reset;
  f.flush(600);
  assert.doesNotMatch(f.document.getElementById('historyItemsBody').innerHTML, /private-before-401/);
  assert.match(f.document.getElementById('historyItemsBody').innerHTML, /已清除/);
  assert.match(f.document.getElementById('historyLoadError').textContent, /重试/);
});

test('history switch-away scopes its late 401 without changing other apiFetch callers', async () => {
  const f = historyTransportFixture();
  f.window.Workbench.switchTab('history');
  f.window.Workbench.switchTab('home');
  f.respond(1, 200, {items: []});
  f.respond(0, 401, {detail: 'history already left'});
  await new Promise(resolve => setImmediate(resolve));
  f.flush(600);
  assert.equal(f.window.location.href, '/workbench');
  assert.deepEqual(f.toasts, []);
  const other = f.window.AppUtils.apiFetch('/api/office/messages');
  f.respond(2, 401, {detail: 'other caller still unauthenticated'});
  await assert.rejects(other, err => err.status === 401);
  f.flush(600);
  assert.equal(f.window.location.href, '/login');
  assert.equal(f.toasts.length, 1);
});

function flowSession(id = 'A', extra = {}) {
  const sessionId = /^[a-f0-9]{32}$/.test(id) ? id : Buffer.from(id).toString('hex').padEnd(32, '0').slice(0, 32);
  return {id: sessionId, task_id: `task-${id}`, camera_source: `source-${id}`, status: 'running',
    current_present: 1, count_10m: 2, count_30m: 3, count_60m: 4, alert_count: 0, ...extra};
}

function flowFixture({realTransport = false} = {}) {
  const f = fixture();
  const requests = [], channels = [], toasts = [], timers = new Map();
  let timerId = 0;
  for (const id of ['btnStartFlow', 'btnStopFlow', 'flowCameraSource', 'flowPresent', 'flow10m',
    'flow30m', 'flow60m', 'flowAlertCount', 'flowSessionStatus', 'flowPreviewStage', 'flowAlertList']) {
    const element = f.document.getElementById(id);
    const classes = new Set(id === 'btnStopFlow' ? ['d-none'] : []);
    element.classList = {add: name => classes.add(name), remove: name => classes.delete(name),
      contains: name => classes.has(name), toggle(name, enabled) { enabled ? classes.add(name) : classes.delete(name); }};
    element.disabled = false;
    element.prepend = child => { element.innerHTML = child.innerHTML + element.innerHTML; };
  }
  f.document.getElementById('flowCameraSource').value = 'synthetic-camera';
  f.window.location = {href: '/workbench'};
  f.context.setTimeout = (callback, ms) => { const id = ++timerId; timers.set(id, {callback, ms}); return id; };
  f.context.clearTimeout = id => timers.delete(id);
  if (realTransport) {
    f.context.fetch = (url, options) => new Promise((resolve, reject) => requests.push({url, options, resolve, reject}));
    f.document.getElementById('globalToastBox').appendChild = element => toasts.push(element.textContent);
  } else {
    f.window.AppUtils.apiFetch = (url, options, isCurrent) => new Promise((resolve, reject) => requests.push({url, options, isCurrent, resolve, reject}));
    f.window.AppUtils.showToast = (...args) => toasts.push(args);
  }
  f.window.AppUtils.connectChannelWS = (url, token, handlers) => {
    assert.equal(url, '/ws/flow');
    const channel = {handlers, closed: false, close() { this.closed = true; handlers.onStatus?.('disconnected'); }};
    channels.push(channel);
    return channel;
  };
  vm.runInContext(source('workbench.js'), f.context);
  const respond = (index, data, status = 200) => requests[index].resolve(realTransport ? Response.json(data, {status}) : data);
  const start = async (id = 'A') => {
    const pending = f.window.Workbench.startFlow();
    respond(requests.length - 1, flowSession(id));
    await pending;
    return channels.at(-1);
  };
  const frame = (channel, id, extra = {}) => channel.handlers.onMessage({type: 'flow_frame', data: {
    session: flowSession(id), frame_b64: `data:image/jpeg;base64,${id}`, ...extra,
  }});
  const status = (channel, session) => channel.handlers.onMessage({type: 'flow_status', data: {latest_session: session}});
  const value = id => String(f.document.getElementById(id).textContent);
  const html = id => f.document.getElementById(id).innerHTML;
  const flush = ms => { for (const [id, timer] of [...timers]) if (timer.ms === ms) { timers.delete(id); timer.callback(); } };
  return {...f, requests, channels, toasts, timers, respond, start, frame, status, value, html, flush};
}

test('flow accepts only its selected session and task-associated alerts, without duplicate alerts', async () => {
  const f = flowFixture(); const channel = await f.start();
  const alert = {id: 'alert-A', task_id: 'task-A', created_at: 1};
  f.frame(channel, 'A', {alert_item: alert});
  assert.equal(f.value('flowPresent'), '1');
  assert.match(f.html('flowPreviewStage'), /base64,A/);
  assert.match(f.html('flowAlertList'), /alert-A/);
  f.frame(channel, 'A', {alert_item: alert});
  assert.equal((f.html('flowAlertList').match(/alert-A/g) || []).length, 1);
  const before = f.html('flowAlertList');
  f.frame(channel, 'C', {session: flowSession('C', {current_present: 99}), alert_item: {id: 'alert-C', task_id: 'task-C'}});
  assert.equal(f.value('flowPresent'), '1');
  assert.match(f.html('flowPreviewStage'), /base64,A/);
  f.frame(channel, 'A', {alert_item: {id: 'foreign-alert', task_id: 'task-C'}});
  assert.equal(f.html('flowAlertList'), before);
});

test('flow new start clears previous preview and alerts and retires every old channel callback', async () => {
  const f = flowFixture(); const old = await f.start();
  f.frame(old, 'A', {alert_item: {id: 'old-alert', task_id: 'task-A'}});
  const stop = f.window.Workbench.stopFlow();
  f.respond(1, flowSession('A', {status: 'stopped'})); await stop;
  assert.match(f.html('flowPreviewStage'), /base64,A/);
  assert.match(f.html('flowAlertList'), /old-alert/);
  const current = await f.start('B');
  assert.equal(old.closed, true);
  assert.doesNotMatch(f.html('flowPreviewStage'), /base64,A/);
  assert.doesNotMatch(f.html('flowAlertList'), /old-alert/);
  f.frame(current, 'B', {session: flowSession('B', {current_present: 7})});
  f.frame(old, 'B', {session: flowSession('B', {current_present: 99})});
  f.status(old, flowSession('B', {status: 'failed'}));
  old.handlers.onStatus?.('disconnected');
  assert.equal(f.value('flowPresent'), '7');
  assert.match(f.value('flowSessionStatus'), /统计中.*source-B/);
  assert.equal(current.closed, false);
});

test('flow uses matching committed failure snapshots and cannot be resurrected by late frames', async () => {
  const f = flowFixture(); const channel = await f.start();
  f.frame(channel, 'A');
  f.status(channel, flowSession('B', {status: 'stopped'}));
  assert.equal(channel.closed, false);
  f.status(channel, flowSession('A', {status: 'failed', error_message: '摄像头连接中断', current_present: 8,
    alerts: [{id: 'saved-hit', task_id: 'task-A', created_at: 1}]}));
  assert.match(f.value('flowSessionStatus'), /失败.*摄像头连接中断/);
  assert.equal(f.value('flowPresent'), '8');
  assert.match(f.html('flowAlertList'), /saved-hit/);
  assert.equal(channel.closed, true);
  assert.equal(f.document.getElementById('btnStartFlow').classList.contains('d-none'), false);
  f.frame(channel, 'A', {session: flowSession('A', {current_present: 99})});
  assert.equal(f.value('flowPresent'), '8');
});

test('flow disables duplicate start and stop until the owned operation settles', async () => {
  const f = flowFixture();
  const start = f.window.Workbench.startFlow();
  const duplicateStart = f.window.Workbench.startFlow();
  assert.equal(f.requests.length, 1);
  await duplicateStart;
  assert.equal(f.document.getElementById('btnStartFlow').disabled, true);
  f.respond(0, flowSession()); await start;
  const stop = f.window.Workbench.stopFlow();
  const duplicateStop = f.window.Workbench.stopFlow();
  const startDuringStop = f.window.Workbench.startFlow();
  assert.equal(f.requests.length, 2);
  await duplicateStop; await startDuringStop;
  assert.equal(f.document.getElementById('btnStopFlow').disabled, true);
  f.respond(1, flowSession('A', {status: 'stopped'})); await stop;
  assert.equal(f.document.getElementById('btnStartFlow').disabled, false);
  assert.match(f.value('flowSessionStatus'), /已停止/);
});

test('flow old stop success or failure cannot repaint or unlock a new pending start', async () => {
  for (const fail of [false, true]) {
    const f = flowFixture(); const old = await f.start();
    const stop = f.window.Workbench.stopFlow();
    f.status(old, flowSession('A', {status: 'stopped'}));
    const next = f.window.Workbench.startFlow();
    if (fail) f.requests[1].reject(new Error('late stop failure'));
    else f.respond(1, flowSession('A', {status: 'stopped', current_present: 99}));
    await stop;
    assert.equal(f.document.getElementById('btnStartFlow').disabled, true);
    assert.notEqual(f.value('flowPresent'), '99');
    assert.equal(f.toasts.some(args => String(args).includes('late stop failure')), false);
    f.respond(2, flowSession('B')); await next;
    assert.match(f.value('flowSessionStatus'), /统计中.*source-B/);
  }
});

test('flow disconnect is unconfirmed, and reconnect checks its own session rather than global latest', async () => {
  const f = flowFixture(); const channel = await f.start();
  channel.handlers.onStatus('connected');
  f.frame(channel, 'A');
  channel.handlers.onStatus('disconnected');
  assert.match(f.value('flowSessionStatus'), /断开.*未确认停止/);
  assert.equal(f.document.getElementById('btnStartFlow').classList.contains('d-none'), true);
  channel.handlers.onStatus('connected');
  assert.equal(f.requests[1].url, `/api/flow/status?session_id=${flowSession('A').id}`);
  f.respond(1, {models: {}, latest_session: flowSession('B', {status: 'stopped', current_present: 99})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.value('flowPresent'), '1');
  assert.match(f.value('flowSessionStatus'), /待确认/);
  assert.equal(channel.closed, false);
  f.status(channel, flowSession('A', {status: 'stopped', current_present: 6}));
  assert.equal(f.value('flowPresent'), '6');
  assert.match(f.value('flowSessionStatus'), /已停止/);
  assert.equal(channel.closed, true);
});

test('flow reconnect uses a matching terminal HTTP snapshot when its terminal event was missed', async () => {
  const f = flowFixture(); const channel = await f.start();
  channel.handlers.onStatus('disconnected');
  channel.handlers.onStatus('connected');
  f.respond(1, {models: {}, latest_session: flowSession('A', {status: 'failed', error_message: '摄像头读取失败'})});
  await new Promise(resolve => setImmediate(resolve));
  assert.match(f.value('flowSessionStatus'), /失败.*摄像头读取失败/);
  assert.equal(channel.closed, true);
});

test('flow initial status cannot adopt another session or overwrite a later start', async () => {
  const f = flowFixture();
  f.window.Workbench.switchTab('flow');
  const pendingStart = f.window.Workbench.startFlow();
  f.respond(1, flowSession('A')); await pendingStart;
  f.frame(f.channels[0], 'A', {session: flowSession('A', {current_present: 6})});
  f.respond(0, {models: {}, latest_session: flowSession('B', {status: 'stopped', current_present: 99})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.value('flowPresent'), '6');
  assert.match(f.value('flowSessionStatus'), /统计中.*source-A/);
});

test('flow fresher websocket snapshot invalidates an older in-flight reconnect HTTP snapshot', async () => {
  const f = flowFixture(); const channel = await f.start();
  channel.handlers.onStatus('disconnected'); channel.handlers.onStatus('connected');
  f.status(channel, flowSession('A', {current_present: 8}));
  f.frame(channel, 'A', {session: flowSession('A', {current_present: 9})});
  f.respond(1, {models: {}, latest_session: flowSession('A', {current_present: 1})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.value('flowPresent'), '9');
});

test('flow leaving and returning retires channel/status callbacks without restarting the server task', async () => {
  const f = flowFixture(); const old = await f.start();
  f.window.Workbench.switchTab('flow');
  f.window.Workbench.switchTab('home');
  f.respond(2, {items: []});
  f.respond(1, {models: {}, latest_session: flowSession('A', {status: 'stopped', current_present: 99})});
  f.frame(old, 'A', {session: flowSession('A', {current_present: 99})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(old.closed, true);
  assert.equal(f.value('flowPresent'), '1');
  f.window.Workbench.switchTab('flow');
  assert.equal(f.channels.length, 2);
  f.respond(3, {models: {}, latest_session: flowSession('A', {current_present: 5})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.value('flowPresent'), '5');
  assert.equal(f.requests.filter(request => request.url === '/api/flow/start').length, 1);
});

test('flow does not treat absent metrics or an invalid stop response as a confirmed zero or stop', async () => {
  const f = flowFixture();
  const pending = f.window.Workbench.startFlow();
  f.respond(0, flowSession('A', {current_present: null})); await pending;
  assert.equal(f.value('flowPresent'), '—');
  const stop = f.window.Workbench.stopFlow();
  f.respond(1, flowSession('B', {status: 'stopped'})); await stop;
  assert.match(f.value('flowSessionStatus'), /未确认停止/);
  assert.equal(f.document.getElementById('btnStartFlow').classList.contains('d-none'), true);
  assert.equal(f.document.getElementById('btnStopFlow').disabled, false);
});

test('flow real transport current auth failures clear private projection and block late callbacks', async () => {
  for (const status of [401, 403]) {
    const f = flowFixture({realTransport: true}); const channel = await f.start();
    f.frame(channel, 'A', {alert_item: {id: 'private-alert', task_id: 'task-A'}});
    const stop = f.window.Workbench.stopFlow();
    f.respond(1, {detail: 'synthetic loss of access'}, status); await stop;
    assert.doesNotMatch(f.html('flowAlertList'), /private-alert/);
    assert.doesNotMatch(f.html('flowPreviewStage'), /base64,A/);
    assert.match(f.value('flowSessionStatus'), /失效|无权/);
    f.frame(channel, 'A', {session: flowSession('A', {current_present: 99})});
    assert.notEqual(f.value('flowPresent'), '99');
    const count = f.requests.length;
    await f.window.Workbench.startFlow(); await f.window.Workbench.stopFlow();
    assert.equal(f.requests.length, count);
    f.flush(600);
    assert.equal(f.window.location.href, status === 401 ? '/login' : '/workbench');
  }
});

test('flow real transport old stop 401 cannot redirect or disable a later session', async () => {
  const f = flowFixture({realTransport: true}); const old = await f.start();
  const stop = f.window.Workbench.stopFlow();
  f.status(old, flowSession('A', {status: 'stopped'}));
  await f.start('B');
  const toasts = [...f.toasts];
  f.respond(1, {detail: 'late stop unauthorized'}, 401); await stop;
  f.flush(600);
  assert.equal(f.window.location.href, '/workbench');
  assert.match(f.value('flowSessionStatus'), /统计中.*source-B/);
  assert.deepEqual(f.toasts, toasts);
});

test('flow initial global status never adopts another session or fabricates evaluated zeroes', async () => {
  const f = flowFixture();
  f.window.Workbench.switchTab('flow');
  assert.equal(f.value('flowPresent'), '—');
  f.respond(0, {models: {}, latest_session: flowSession('other-operator', {status: 'stopped', current_present: 99})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.value('flowPresent'), '—');
  assert.match(f.value('flowSessionStatus'), /未开始.*未知/);
  assert.equal(f.channels.length, 0);
});

test('flow start failure retires only its own pending controls and allows an explicit retry', async () => {
  const f = flowFixture();
  const first = f.window.Workbench.startFlow();
  f.requests[0].reject(new Error('synthetic camera failure')); await first;
  assert.equal(f.document.getElementById('btnStartFlow').disabled, false);
  assert.equal(f.channels.length, 0);
  assert.equal(f.value('flowPresent'), '—');
  assert.ok(f.toasts.some(args => args[0] === 'synthetic camera failure'));
  await f.start('B');
  assert.match(f.value('flowSessionStatus'), /统计中.*source-B/);
});

test('flow pending start resolves without reopening a departed view, and can be reconciled on return', async () => {
  const f = flowFixture();
  f.window.Workbench.switchTab('flow');
  const start = f.window.Workbench.startFlow();
  f.window.Workbench.switchTab('home');
  f.respond(2, {items: []});
  f.respond(1, flowSession('A')); await start;
  f.respond(0, {models: {}, latest_session: flowSession('B', {status: 'stopped', current_present: 99})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.channels.length, 0);
  assert.notEqual(f.value('flowPresent'), '99');
  f.window.Workbench.switchTab('flow');
  assert.equal(f.channels.length, 1);
  f.respond(3, {models: {}, latest_session: flowSession('A', {status: 'stopped', current_present: 5})});
  await new Promise(resolve => setImmediate(resolve));
  assert.match(f.value('flowSessionStatus'), /已停止/);
  assert.equal(f.value('flowPresent'), '5');
  assert.equal(f.requests.filter(request => request.url === '/api/flow/start').length, 1);
});

test('flow rejects older observed frames and escapes capture markup without creating external images', async () => {
  const f = flowFixture(); const channel = await f.start();
  f.frame(channel, 'A', {observed_at: 20, session: flowSession('A', {current_present: 8}),
    alert_item: {id: 'alert-safe', task_id: 'task-A', annotated_url: 'https://outside.invalid/image', created_at: 20}});
  f.frame(channel, 'A', {observed_at: 10, session: flowSession('A', {current_present: 99})});
  assert.equal(f.value('flowPresent'), '8');
  const preview = f.html('flowPreviewStage');
  f.frame(channel, 'A', {observed_at: 21, frame_b64: '\" onerror=\"bad'});
  assert.equal(f.html('flowPreviewStage'), preview);
  assert.doesNotMatch(f.html('flowAlertList'), /<img|outside.invalid/);
});

test('flow failed stop response preserves outcome and never announces normal completion', async () => {
  const f = flowFixture(); await f.start();
  const stop = f.window.Workbench.stopFlow();
  f.respond(1, flowSession('A', {status: 'failed', error_message: 'unsafe internal path /private'})); await stop;
  assert.match(f.value('flowSessionStatus'), /失败.*异常中断/);
  assert.doesNotMatch(f.value('flowSessionStatus'), /private/);
  assert.deepEqual(f.toasts.at(-1), ['本次统计异常结束，累计数据与告警已保留', 'warning']);
});

test('flow owned status reconnect confirms its terminal even after another operator updates global latest', async () => {
  for (const status of ['stopped', 'failed']) {
    const f=flowFixture();const channel=await f.start();
    f.frame(channel,'A',{alert_item:{id:'own-hit',task_id:'task-A',created_at:1}});
    channel.handlers.onStatus('disconnected');channel.handlers.onStatus('connected');
    const request=f.requests[1],url=new URL(request.url,'https://vision.example.com');
    const own=flowSession('A',{status,current_present:6,error_message:'摄像头读取失败',alerts:[{id:'own-hit',task_id:'task-A',created_at:1}]}),
      other=flowSession('B',{current_present:99});
    f.respond(1,{models:{},latest_session:url.searchParams.get('session_id')===own.id?own:other});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(url.pathname,'/api/flow/status');
    assert.deepEqual([...url.searchParams],[['session_id',own.id]]);
    assert.equal(f.value('flowPresent'),'6');
    assert.match(f.value('flowSessionStatus'),status==='stopped'?/已停止/:/失败.*摄像头读取失败/);
    assert.match(f.html('flowAlertList'),/own-hit/);
    assert.equal(channel.closed,true);
    assert.equal(f.requests.length,2);
  }
});

test('flow owned status return queries the captured session without starting or adopting a global task', async () => {
  const f=flowFixture();await f.start();
  f.window.Workbench.switchTab('home');f.respond(1,{items:[]});
  f.window.Workbench.switchTab('flow');
  const request=f.requests[2],url=new URL(request.url,'https://vision.example.com');
  assert.equal(url.searchParams.get('session_id'),flowSession('A').id);
  f.respond(2,{models:{},latest_session:flowSession('A',{status:'stopped',current_present:4})});
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(f.value('flowSessionStatus'),/已停止/);assert.equal(f.value('flowPresent'),'4');
  assert.equal(f.requests.filter(r=>r.url==='/api/flow/start').length,1);
});

test('flow owned status absent local session reads models only and never adopts global latest', async () => {
  const f=flowFixture();f.window.Workbench.switchTab('flow');
  assert.equal(f.requests[0].url,'/api/flow/status');
  f.respond(0,{models:{yunet:{ready:true,label:'synthetic model ready'}},latest_session:flowSession('B',{current_present:99})});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.document.getElementById('flowYunetBadge').textContent,'synthetic model ready');
  assert.equal(f.value('flowPresent'),'—');assert.match(f.value('flowSessionStatus'),/未开始/);
  assert.equal(f.channels.length,0);
});

test('flow owned status missing or timed-out read remains unconfirmed with no global fallback', async () => {
  for (const status of [404,408]) {
    const f=flowFixture();const channel=await f.start();f.frame(channel,'A');
    channel.handlers.onStatus('disconnected');channel.handlers.onStatus('connected');
    const error=new Error(status===404?'会话不存在或不可访问':'synthetic request timeout');error.status=status;
    f.requests[1].reject(error);await new Promise(resolve=>setImmediate(resolve));
    assert.equal(f.requests[1].url,`/api/flow/status?session_id=${flowSession('A').id}`);
    assert.equal(f.requests.length,2);assert.equal(channel.closed,false);
    assert.match(f.value('flowSessionStatus'),/待确认.*未确认停止/);
    assert.equal(f.value('flowPresent'),'1');assert.match(f.html('flowPreviewStage'),/base64,A/);
    assert.equal(f.document.getElementById('btnStartFlow').classList.contains('d-none'),true);
    assert.equal(f.document.getElementById('btnStopFlow').disabled,false);
  }
});

test('flow owned status rejects a foreign session or wrong task without confirming terminal state', async () => {
  for (const snapshot of [flowSession('B',{status:'stopped'}),flowSession('A',{status:'stopped',task_id:'foreign-task'}),null]) {
    const f=flowFixture();const channel=await f.start();
    channel.handlers.onStatus('disconnected');channel.handlers.onStatus('connected');
    assert.equal(new URL(f.requests[1].url,'https://vision.example.com').searchParams.get('session_id'),flowSession('A').id);
    f.respond(1,{models:{},latest_session:snapshot});await new Promise(resolve=>setImmediate(resolve));
    assert.equal(channel.closed,false);assert.match(f.value('flowSessionStatus'),/待确认/);
    assert.equal(f.requests.length,2);
  }
});

test('flow owned status retired response and 401 cannot affect a newer session', async () => {
  for (const status of [200,401]) {
    const f=flowFixture({realTransport:true});const old=await f.start();
    old.handlers.onStatus('disconnected');old.handlers.onStatus('connected');
    assert.equal(f.requests[1].url,`/api/flow/status?session_id=${flowSession('A').id}`);
    f.status(old,flowSession('A',{status:'stopped'}));
    const current=await f.start('B');f.frame(current,'B',{session:flowSession('B',{current_present:7})});
    const before=[...f.toasts];
    f.respond(1,status===200?{models:{},latest_session:flowSession('A',{status:'failed',current_present:99})}:{detail:'synthetic expired status'},status);
    await new Promise(resolve=>setImmediate(resolve));f.flush(600);
    assert.equal(f.value('flowPresent'),'7');assert.match(f.value('flowSessionStatus'),/统计中.*source-B/);
    assert.equal(f.window.location.href,'/workbench');assert.deepEqual(f.toasts,before);
    assert.equal(current.closed,false);
  }
});

test('flow owned status newer channel snapshot outranks an in-flight exact HTTP snapshot', async () => {
  const f=flowFixture();const channel=await f.start();
  channel.handlers.onStatus('disconnected');channel.handlers.onStatus('connected');
  assert.equal(f.requests[1].url,`/api/flow/status?session_id=${flowSession('A').id}`);
  f.status(channel,flowSession('A',{current_present:5}));f.frame(channel,'A',{session:flowSession('A',{current_present:8})});
  f.respond(1,{models:{},latest_session:flowSession('A',{current_present:1})});await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.value('flowPresent'),'8');assert.match(f.value('flowSessionStatus'),/统计中/);
});

test('flow owned status malformed captured ID never falls back to global status', async () => {
  const f=flowFixture();const pending=f.window.Workbench.startFlow();
  f.respond(0,flowSession('A',{id:'not-an-owned-id?session_id=other'}));await pending;
  const channel=f.channels[0];channel.handlers.onStatus('disconnected');channel.handlers.onStatus('connected');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.requests.length,1);assert.match(f.value('flowSessionStatus'),/待确认.*未确认停止/);
  assert.ok(f.toasts.some(args=>String(args).includes('会话编号')));
  assert.equal(channel.closed,false);
});

test('flow owned status repeated connected notification sends only one exact query per reconnect', async () => {
  const f=flowFixture();const channel=await f.start();
  channel.handlers.onStatus('disconnected');channel.handlers.onStatus('connected');channel.handlers.onStatus('connected');
  assert.equal(f.requests.length,2);
  const url=new URL(f.requests[1].url,'https://vision.example.com');
  assert.deepEqual([...url.searchParams],[['session_id',flowSession('A').id]]);
  f.respond(1,{models:{},latest_session:flowSession('A')});await new Promise(resolve=>setImmediate(resolve));
  f.frame(channel,'A',{session:flowSession('A',{current_present:3})});assert.equal(f.value('flowPresent'),'3');
});

test('flow owned status current 401 or 403 clears private projection and preserves current auth behavior', async () => {
  for(const status of [401,403]){
    const f=flowFixture({realTransport:true});const channel=await f.start();
    f.frame(channel,'A',{alert_item:{id:'private-owned-hit',task_id:'task-A'}});
    channel.handlers.onStatus('disconnected');channel.handlers.onStatus('connected');
    assert.equal(f.requests[1].url,`/api/flow/status?session_id=${flowSession('A').id}`);
    f.respond(1,{detail:'synthetic access revoked'},status);await new Promise(resolve=>setImmediate(resolve));
    assert.doesNotMatch(f.html('flowAlertList'),/private-owned-hit/);assert.doesNotMatch(f.html('flowPreviewStage'),/base64,A/);
    assert.match(f.value('flowSessionStatus'),/失效|无权/);assert.equal(channel.closed,true);
    f.flush(600);assert.equal(f.window.location.href,status===401?'/login':'/workbench');
    assert.equal(f.requests.length,2);
  }
});

function modelVersion(id = 'nano-A', extra = {}) {
  return {id, tier: 'YOLO11n', version_name: id, file_exists: true, active_modes: [], is_active: false, ...extra};
}

function modelPickerFixture({realTransport = false} = {}) {
  const f = fixture({userId: 7, username: 'synthetic-admin', isAdmin: true});
  const requests = [], toasts = [], bindings = new Map(), timers = new Map();
  let timerId = 0;
  f.window.location = {href: '/admin/annotations'};
  f.context.FormData = FormData;
  for (const id of ['registerModelForm', 'systemConfigForm', 'reloadModelVersions']) {
    f.document.getElementById(id).addEventListener = (event, callback) => bindings.set(`${id}:${event}`, callback);
  }
  const tbody = f.document.getElementById('modelVersionsBody');
  let markup = '', controls = [];
  Object.defineProperty(tbody, 'innerHTML', {get: () => markup, set: html => {
    markup = html;
    controls = [...html.matchAll(/<(?:input|button)\b[^>]*>/g)].map(match => {
      const tag = match[0];
      const attrs = Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(m => [m[1], decode(m[2])]));
      const el = {tagName: tag.startsWith('<input') ? 'INPUT' : 'BUTTON', value: attrs.value || '',
        checked: /\schecked(?:\s|>)/.test(tag), disabled: /\sdisabled(?:\s|>)/.test(tag),
        getAttribute: name => attrs[name] ?? null, dataset: {}};
      if (attrs.id) f.elements.set(attrs.id, el);
      return el;
    });
  }});
  const select = selector => {
    let result = controls.filter(el => el.tagName === 'INPUT' && el.getAttribute('type') === 'checkbox');
    for (const m of selector.matchAll(/\[([\w-]+)="([^"]*)"\]/g)) result = result.filter(el => el.getAttribute(m[1]) === m[2]);
    if (selector.includes(':checked')) result = result.filter(el => el.checked);
    return result;
  };
  tbody.querySelectorAll = selector => selector === 'input, button' ? controls : selector.includes('input') ? select(selector) : controls;
  f.document.querySelectorAll = selector => selector.includes('input') ? select(selector) : [];
  f.context.setTimeout = (callback, ms) => {const id = ++timerId; timers.set(id, {callback, ms}); return id;};
  f.context.clearTimeout = id => timers.delete(id);
  const transport = (url, options, isCurrent) => {
    if (url === '/api/admin/models' || /\/models\/[^/]+\/activate$/.test(url)) {
      return new Promise((resolve, reject) => requests.push({url, options, isCurrent, resolve, reject}));
    }
    const data = url === '/api/admin/system-config' ? {} : {items: [], tasks: [], samples: []};
    return Promise.resolve(realTransport ? Response.json(data) : data);
  };
  if (realTransport) {
    f.context.fetch = transport;
    f.document.getElementById('globalToastBox').appendChild = element => toasts.push(element.textContent);
  } else {
    f.window.AppUtils.apiFetch = transport;
    f.window.AppUtils.showToast = (...args) => toasts.push(args);
  }
  vm.runInContext(source('admin.js'), f.context);
  const respond = (index, versions, status = 200) => {
    const data = Array.isArray(versions) ? {versions} : versions;
    requests[index].resolve(realTransport ? Response.json(data, {status}) : data);
  };
  const init = async versions => {
    const pending = f.window.AdminApp.initAnnotationsPage();
    respond(requests.length - 1, versions); await pending;
  };
  const choose = (id, mode) => {
    const button = controls.find(el => el.tagName === 'BUTTON'
      && JSON.parse(el.getAttribute('data-app-args') || '[]')[0] === id);
    assert(button, `model action for ${id}`);
    const token = JSON.parse(button.getAttribute('data-app-args'))[1];
    const candidates = select('input[type="checkbox"]');
    const control = candidates.find(el => el.value === mode && el.getAttribute('data-model-version') === id);
    assert(control, `mode ${mode} for ${id}`); control.checked = true;
    return {button, token, control};
  };
  const activate = button => f.window.AdminApp.activateModel(...JSON.parse(button.getAttribute('data-app-args')));
  const refresh = () => bindings.get('reloadModelVersions:click')();
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const flush = ms => {for (const [id, timer] of [...timers]) if (timer.ms === ms) {timers.delete(id); timer.callback();}};
  return {...f, requests, toasts, bindings, respond, init, choose, activate, refresh, settle, flush,
    html: () => tbody.innerHTML, controls: () => controls};
}

test('model picker shows actual Chinese bindings and keeps partially or fully active versions selectable', async () => {
  const f = modelPickerFixture();
  await f.init([modelVersion('n', {active_modes: ['flow'], is_active: true}),
    modelVersion('l', {tier: 'YOLO11l', active_modes: ['static_image', 'video_file'], is_active: true})]);
  assert.match(f.html(), /人流统计/);
  assert.match(f.html(), /摄像头实时比对/);
  assert.match(f.html(), /静态图片/);
  assert.match(f.html(), /视频抽帧/);
  assert.equal(f.controls().filter(el => el.tagName === 'INPUT').length, 4);
  assert.equal(f.controls().filter(el => el.tagName === 'BUTTON').length, 2);
  assert.equal(f.choose('n', 'lan_camera').control.disabled, false);
  assert.equal(f.choose('l', 'video_file').control.disabled, false);
  assert.match(f.document.getElementById('modelVersionStatus').textContent, /未选.*保持/);
});

test('model picker refuses empty selections, unavailable files, unknown tiers and cross-tier tampering', async () => {
  const f = modelPickerFixture();
  await f.init([modelVersion(), modelVersion('missing', {file_exists: false}), modelVersion('unknown', {tier:'other'}),
    modelVersion('indeterminate', {file_exists: 'true'})]);
  const buttons = f.controls().filter(el => el.tagName === 'BUTTON');
  const empty = f.activate(buttons[0]);
  assert.equal(f.requests.length, 1);
  await empty;
  const picked = f.choose('nano-A', 'flow'); picked.control.value = 'video_file';
  await f.activate(picked.button);
  assert.equal(f.requests.length, 1);
  for (const id of ['missing','unknown','indeterminate']) {
    const button = buttons.find(el => JSON.parse(el.getAttribute('data-app-args'))[0] === id);
    assert(button.disabled); await f.activate(button);
  }
  assert.equal(f.requests.length, 1);
});

test('model picker posts explicit selected modes only and waits for authoritative reload before success', async () => {
  const f = modelPickerFixture(); await f.init([modelVersion()]);
  const picked=f.choose('nano-A', 'flow');
  const pending=f.activate(picked.button);
  assert.equal(picked.control.disabled,true);
  assert.equal(picked.button.disabled,true);
  assert.deepEqual(JSON.parse(f.requests[1].options.body), {modes:['flow']});
  assert.equal(f.requests[1].url,'/api/admin/models/nano-A/activate');
  f.respond(1, {modes:{flow:{ready:true}}}); await f.settle();
  assert.equal(f.requests[2].url,'/api/admin/models');
  assert.equal(f.toasts.some(args=>args[1]==='success'),false);
  f.respond(2,[modelVersion('nano-A',{active_modes:['flow'],is_active:true})]); await pending;
  assert.equal(f.toasts.filter(args=>args[1]==='success').length,1);
  assert.match(f.html(),/人流统计/);
  assert.equal(f.controls().filter(el=>el.tagName==='INPUT'&&el.checked).length,0);
});

test('model picker can explicitly assign both allowed modes for either tier and blocks concurrent writes', async () => {
  for (const [tier,modes] of [['YOLO11n',['lan_camera','flow']],['YOLO11l',['static_image','video_file']]]) {
    const f=modelPickerFixture(); await f.init([modelVersion('target',{tier}),modelVersion('other',{tier})]);
    const picked=f.choose('target',modes[0]); f.choose('target',modes[1]);
    const pending=f.activate(picked.button);
    await f.activate(picked.button);
    await f.activate(f.choose('other',modes[0]).button);
    assert.equal(f.requests.length,2);
    assert.deepEqual(JSON.parse(f.requests[1].options.body),{modes});
    f.respond(1,{}); await f.settle();
    f.respond(2,[modelVersion('target',{tier,active_modes:modes,is_active:true}),modelVersion('other',{tier})]); await pending;
    assert.equal(f.toasts.filter(args=>args[1]==='success').length,1);
  }
});

test('model picker preserves choices on activation failure and requires fresh state before another write', async () => {
  const f=modelPickerFixture(); await f.init([modelVersion()]);
  const picked=f.choose('nano-A','flow'); const pending=f.activate(picked.button);
  f.requests[1].reject(new Error('synthetic switch failure')); await pending;
  assert.equal(picked.control.checked,true);
  assert.equal(f.toasts.some(args=>args[1]==='success'),false);
  assert.match(f.document.getElementById('modelVersionStatus').textContent,/失败.*刷新/);
  await f.activate(picked.button); assert.equal(f.requests.length,2);
  const refresh=f.refresh(); f.respond(2,[modelVersion()]); await refresh;
  assert.equal(f.choose('nano-A','flow').control.disabled,false);
});

test('model picker never reports confirmed activation when reload fails or returns different bindings', async () => {
  for (const fail of [false,true]) {
    const f=modelPickerFixture();await f.init([modelVersion()]);
    const pending=f.activate(f.choose('nano-A','flow').button);
    f.respond(1,{});await f.settle();
    if(fail)f.requests[2].reject(new Error('synthetic refresh failure'));
    else f.respond(2,[modelVersion()]);
    await pending;
    assert.equal(f.toasts.some(args=>args[1]==='success'),false);
    assert.match(f.document.getElementById('modelVersionStatus').textContent,/未确认|未能确认/);
  }
});

test('model picker last read wins and retained old action cannot consume a refreshed selection', async () => {
  const f=modelPickerFixture();await f.init([modelVersion()]);
  const old=f.choose('nano-A','flow').button;
  const a=f.refresh(),b=f.refresh();
  f.respond(2,[modelVersion('nano-A',{version_name:'current-B'})]);await b;
  f.respond(1,[modelVersion('nano-A',{version_name:'retired-A'})]);await a;
  assert.match(f.html(),/current-B/);assert.doesNotMatch(f.html(),/retired-A/);
  f.choose('nano-A','lan_camera');await f.activate(old);
  assert.equal(f.requests.length,3);
});

test('model picker invalid list payload fails closed instead of showing an empty confirmed list', async () => {
  const f=modelPickerFixture();const pending=f.window.AdminApp.initAnnotationsPage();
  f.respond(0,{versions:null});await pending;
  assert.match(f.document.getElementById('modelVersionStatus').textContent,/失败|无效/);
  assert.equal(f.controls().filter(el=>el.tagName==='BUTTON'&&!el.disabled).length,0);
  assert.equal(f.toasts.some(args=>args[1]==='success'),false);
});

test('model picker permission loss clears rows and rejects late response and retained controls', async () => {
  const f=modelPickerFixture();await f.init([modelVersion()]);
  const old=f.choose('nano-A','flow').button;const pending=f.activate(old);
  f.window.APP_CONFIG.isAdmin=false;
  f.respond(1,{});await pending;
  assert.doesNotMatch(f.html(),/nano-A/);
  assert.match(f.document.getElementById('modelVersionStatus').textContent,/权限|无权/);
  await f.activate(old);assert.equal(f.requests.length,2);
});

test('model picker account switch cannot let an old finally unlock or repaint the new actor read', async () => {
  const f=modelPickerFixture();await f.init([modelVersion()]);
  const old=f.activate(f.choose('nano-A','flow').button);
  f.window.APP_CONFIG={userId:8,username:'synthetic-admin-B',isAdmin:true};
  const next=f.refresh();
  f.respond(1,{});await old;
  assert.equal(f.document.getElementById('reloadModelVersions').disabled,true);
  assert.doesNotMatch(f.html(),/nano-A/);
  f.respond(2,[modelVersion('actor-B')]);await next;
  assert.match(f.html(),/actor-B/);
  assert.equal(f.toasts.some(args=>args[1]==='success'),false);
});

test('model picker real transport clears current 401/403 and keeps the current login redirect', async () => {
  for(const status of [401,403]){
    const f=modelPickerFixture({realTransport:true});await f.init([modelVersion()]);
    const pending=f.activate(f.choose('nano-A','flow').button);
    f.respond(1,{detail:'synthetic permission loss'},status);await pending;
    assert.doesNotMatch(f.html(),/nano-A/);
    assert.match(f.document.getElementById('modelVersionStatus').textContent,/权限|失效|无权/);
    f.flush(600);assert.equal(f.window.location.href,status===401?'/login':'/admin/annotations');
    assert.equal(f.requests.length,2);
  }
});

test('model picker generated actions remain delegated, escaped, labelled and keyboard-native', async () => {
  const f=modelPickerFixture();await f.init([modelVersion('safe',{version_name:'<img src=x onerror=bad>'})]);
  assert.match(f.html(),/&lt;img/);assert.doesNotMatch(f.html(),/<img/);
  assert.match(f.html(),/<label\b[^>]*for="[^"]+"/);
  assert.match(f.html(),/<input\b[^>]*type="checkbox"/);
  assert.doesNotMatch(f.html(),/\son(?:click|change)\s*=/i);
  const picked=f.choose('safe','flow');
  const [action,args]=actions(f.html()).find(([action])=>action==='AdminApp.activateModel');
  assert(action);const seen=[];
  f.window.AdminApp.activateModel=(...a)=>seen.push(a);f.dispatch(action,args);
  assert.deepEqual(seen,[JSON.parse(picked.button.getAttribute('data-app-args'))]);
});

test('model picker blocks writes during loading and never offers unknown authority a model list', async () => {
  const f=modelPickerFixture();await f.init([modelVersion()]);
  const picked=f.choose('nano-A','flow'),pending=f.refresh();
  assert.equal(picked.button.disabled,true);assert.equal(picked.control.disabled,true);
  await f.activate(picked.button);assert.equal(f.requests.length,2);
  assert.match(f.document.getElementById('modelVersionStatus').textContent,/正在读取.*未确认/);
  f.respond(1,[modelVersion()]);await pending;
  const unknown=modelPickerFixture();unknown.window.APP_CONFIG.isAdmin=false;
  await unknown.window.AdminApp.initAnnotationsPage();
  assert.equal(unknown.requests.length,0);
  assert.match(unknown.document.getElementById('modelVersionStatus').textContent,/权限/);
});

test('model picker failed manual reload retains clearly stale bindings and selections without enabling writes', async () => {
  const f=modelPickerFixture();await f.init([modelVersion()]);
  const picked=f.choose('nano-A','flow'),pending=f.refresh();
  f.requests[1].reject(new Error('synthetic offline'));await pending;
  assert.equal(picked.control.checked,true);
  assert.equal(picked.button.disabled,true);
  assert.equal(f.document.getElementById('reloadModelVersions').disabled,false);
  assert.match(f.document.getElementById('modelVersionStatus').textContent,/失败.*旧绑定.*刷新/);
  await f.activate(picked.button);assert.equal(f.requests.length,2);
});

test('model picker real transport ignores a superseded list 401 after a newer authoritative list', async () => {
  const f=modelPickerFixture({realTransport:true});await f.init([modelVersion()]);
  const old=f.refresh(),current=f.refresh();
  f.respond(2,[modelVersion('new-list')]);await current;
  f.respond(1,{detail:'synthetic obsolete read'},401);await old;f.flush(600);
  assert.equal(f.window.location.href,'/admin/annotations');
  assert.match(f.html(),/new-list/);
  assert.deepEqual(f.toasts,[]);
});

test('model picker real transport old actor 401 cannot redirect the next actor or consume its request', async () => {
  const f=modelPickerFixture({realTransport:true});await f.init([modelVersion()]);
  const old=f.activate(f.choose('nano-A','flow').button);
  f.window.APP_CONFIG={userId:8,username:'synthetic-admin-B',isAdmin:true};
  const current=f.refresh();
  f.respond(1,{detail:'synthetic obsolete activation'},401);await old;f.flush(600);
  assert.equal(f.window.location.href,'/admin/annotations');
  assert.equal(f.document.getElementById('reloadModelVersions').disabled,true);
  assert.deepEqual(f.toasts,[]);
  f.respond(2,[modelVersion('actor-B')]);await current;
  assert.match(f.html(),/actor-B/);
});

test('model picker real transport permission failure during post-activation read is not overwritten by success', async () => {
  for(const status of [401,403]){
    const f=modelPickerFixture({realTransport:true});await f.init([modelVersion()]);
    const pending=f.activate(f.choose('nano-A','flow').button);
    f.respond(1,{});await f.settle();
    f.respond(2,{detail:'synthetic read permission revoked'},status);await pending;
    assert.doesNotMatch(f.html(),/nano-A/);
    assert.match(f.document.getElementById('modelVersionStatus').textContent,/失效|无权/);
    assert.equal(f.toasts.some(message=>String(message).includes('服务端确认')),false);
    f.flush(600);assert.equal(f.window.location.href,status===401?'/login':'/admin/annotations');
  }
});

test('model picker template explains tier scope and preserves native status, refresh and existing forms', () => {
  const html=fs.readFileSync(path.join(root,'app/templates/admin/annotations.html'),'utf8');
  assert.match(html,/<button\b[^>]*type="button"[^>]*id="reloadModelVersions"/);
  assert.match(html,/<div\b[^>]*id="modelVersionStatus"[^>]*role="status"[^>]*aria-live="polite"/);
  assert.match(html,/未选模式保持原绑定/);
  for(const id of ['registerModelForm','systemConfigForm','modelTier','modelVerName','modelFileInput','modelFilePath']) {
    assert.match(html,new RegExp(`id="${id}"`));
  }
});

test('model picker fieldsets contain visually hidden legends without removing accessible names', async () => {
  const f=modelPickerFixture();
  await f.init([modelVersion('n1'),modelVersion('n2',{active_modes:['flow'],is_active:true}),
    modelVersion('l1',{tier:'YOLO11l'}),modelVersion('l2',{tier:'YOLO11l',file_exists:false})]);
  const groups=[...f.html().matchAll(/<fieldset\b([^>]*)>([\s\S]*?)<\/fieldset>/g)];
  assert.equal(groups.length,4);
  for(const [,attrs,content] of groups){
    assert.match(attrs,/class="[^"]*\bposition-relative\b[^"]*"/);
    assert.match(content,/<legend class="visually-hidden">为 [^<]+ 选择生效模式<\/legend>/);
    assert.doesNotMatch(attrs,/\bhidden\b|overflow/);
  }
  const bootstrapCSS=fs.readFileSync(path.join(root,'app/static/vendor/bootstrap.min.css'),'utf8');
  assert.match(bootstrapCSS,/\.position-relative\{position:relative!important\}/);
});

test('all templates/scripts have nonce-compatible actions and no inline event handlers', () => {
  const templateRoot = path.join(root,'app/templates');
  const files = fs.readdirSync(templateRoot, {recursive:true}).filter(x => x.endsWith('.html'));
  assert.equal(files.length, 10);
  for (const file of files) {
    const html = fs.readFileSync(path.join(templateRoot,file),'utf8');
    for (const tag of html.matchAll(/<script\b[^>]*>/g)) assert.match(tag[0], /nonce="\{\{ csp_nonce \}\}"/,file);
    assert.doesNotMatch(html, /\son[a-z]+\s*=/i,file);
  }
  for (const file of ['base.js','admin.js','workbench.js','big_screen.js']) {
    assert.doesNotMatch(source(file), /\son(?:click|change)\s*=/i,file);
    assert.doesNotMatch(source(file), /\beval\(|new Function\(/,file);
  }
});

test('server theme preserves responsive navigation, readable focus, reduced motion, and split login', () => {
  const css = fs.readFileSync(path.join(root, 'app/static/css/base.css'), 'utf8');
  const login = fs.readFileSync(path.join(root, 'app/templates/login.html'), 'utf8');
  assert.equal([...css.matchAll(/:root\s*\{/g)].length, 1, 'one consolidated theme');
  assert.match(css, /:focus-visible\s*\{[^}]*outline:\s*2px/s);
  assert.match(css, /@media\s*\(prefers-reduced-motion:\s*reduce\)/);
  assert.doesNotMatch(css, /animation:[^;]*\binfinite\b/);
  assert.match(css, /\.sidebar-nav\s*\{[^}]*width:\s*224px/s);
  assert.match(css, /@media\s*\(max-width:\s*920px\)[\s\S]*?\.sidebar-nav[\s\S]*?overflow-x:\s*auto/);
  assert.match(css, /\.sidebar-nav\s+\.nav\.flex-column[^}]*flex-direction:\s*row\s*!important/);
  assert.match(login, /<main class="login-shell">[\s\S]*?<section class="login-visual"/);
  assert.match(login, /<section class="login-pane"/);
  assert.match(login, /id="loginForm"/);
  assert.match(login, /id="username"/);
  assert.match(login, /id="password"/);
  assert.match(login, /id="loginBtn"/);
  assert.match(login, /fetch\("\/api\/auth\/login"/);
  assert.match(login, /credentials:\s*"same-origin"/);
  assert.match(login, /<script nonce="\{\{ csp_nonce \}\}">/);
  assert.doesNotMatch(login, /\son[a-z]+\s*=/i);
  assert.doesNotMatch(login, /\sstyle\s*=/i);
});

test('visual icons resolve locally and reaction controls preserve their delegated emoji payloads', () => {
  const templateRoot = path.join(root, 'app/templates');
  const base = fs.readFileSync(path.join(templateRoot, 'base.html'), 'utf8');
  const index = fs.readFileSync(path.join(templateRoot, 'index.html'), 'utf8');
  const login = fs.readFileSync(path.join(templateRoot, 'login.html'), 'utf8');
  const admin = fs.readFileSync(path.join(templateRoot, 'admin/base_admin.html'), 'utf8');
  for (const [html, shared] of [[index, base], [login, base], [admin, admin]]) {
    const symbols = new Set([...shared.matchAll(/<symbol id="([^"]+)"/g)].map(m => m[1]));
    for (const match of html.matchAll(/<use href="([^"]+)"/g)) {
      assert.ok(match[1].startsWith('#') && symbols.has(match[1].slice(1)), match[1]);
    }
  }
  for (const tab of ['home', 'screening', 'flow', 'history', 'office', 'agent']) {
    assert.ok(index.includes('type="button" class="nav-link' + (tab === 'home' ? ' active' : '') + '" data-tab="' + tab + '"'));
  }
  const seen = [];
  const f = fixture();
  f.window.Workbench = {sendOfficeEmoji: emoji => seen.push(emoji)};
  for (const [action,args] of actions(index).filter(([name]) => name === 'Workbench.sendOfficeEmoji')) f.dispatch(action,args);
  assert.deepEqual(seen, ['👍','🚨','✅','👀','⚠️']);
  for (const tag of index.matchAll(/<button\b[^>]*class="btn reaction-button"[^>]*>/g)) {
    assert.match(tag[0], /aria-label="[^"]+"/);
  }
  assert.doesNotMatch(base + admin, /btn-danger" data-app-click="AppUtils.doLogout"/);
});
