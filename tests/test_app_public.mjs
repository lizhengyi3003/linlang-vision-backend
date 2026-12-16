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
      if (!elements.has(id)) elements.set(id, { value: '', innerHTML: '', textContent: '' });
      return elements.get(id);
    },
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
