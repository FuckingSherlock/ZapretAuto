'use strict';

// Real renderer, navigation, modal and fetch wrapper. Every URL is fulfilled locally or aborted.
const assert = require('node:assert/strict');
const path = require('node:path');
const { test } = require('node:test');
const { existsSync } = require('node:fs');
let chromium;
try { ({ chromium } = require('playwright')); } catch { /* Optional browser suite. */ }
const offline = { skip: !chromium || !existsSync(chromium.executablePath()) };
const root = process.env.ZAPRET_UI_STATIC || path.join(__dirname, '../src/orch/ui/static');
const origin = 'https://locks.test';
const locks = '/api/locked';
const bulk = locks + '/unlock-all';
const status = '/api/status';
const rows = [
  { domain: 'alpha.test', askey: 'http', strategy: 3, user_locked: false, is_blocked: false },
  { domain: 'alpha.test', askey: 'tls', strategy: 1, user_locked: true, is_blocked: false },
  { domain: 'beta.test', askey: 'tls', strategy: 4, user_locked: false, is_blocked: true },
];
const key = ({ domain, askey }) => ({ domain, askey });
const identity = ({ domain, askey, strategy, user_locked }) => ({ domain, askey, strategy, user_locked });
function stopped(split = false) {
  const instance = (name, enabled) => ({
    name, enabled, running: false, pid: null, log_id: null, last_error: null,
    tcp_ports: '443', udp_ports: '443', capture_inbound: name === 'general',
  });
  const result = {
    running: false, phase: 'stopped', pid: null, log_id: null, last_error: null, last_exit_info: null,
    workspace: { install_root: 'C:/Fixture', mirror_ok: true, mirror_diff: [] },
  };
  if (split) result.engines = { enabled: true, primary: 'general',
    instances: { general: instance('general', true), games: instance('games', false) } };
  return result;
}
const running = () => ({ ...stopped(), running: true, phase: 'running', pid: 4321, log_id: 'test' });
const askeys = ['http', 'tls'];
function snapshot(db, query) {
  const filter = query.get('filter') || '', askey = query.get('askey');
  const items = db.items.filter(row => row.domain.includes(filter) && (!askey || row.askey === askey));
  return {
    items, askeys, shown: items.length, counts: { total: db.items.length,
      ...Object.fromEntries(askeys.map(a => [a, db.items.filter(row => row.askey === a).length])) },
    ...(db.bulk ? { capabilities: { unlock_all: true } } : {}),
  };
}

let browser;
test.before(async () => {
  if (!offline.skip) browser = await chromium.launch({ executablePath: chromium.executablePath() });
});
test.after(async () => { await browser?.close(); });

async function setup(t, overrides = {}) {
  const db = { items: structuredClone(rows), bulk: false, status: stopped(), ...overrides };
  const page = await browser.newPage({ serviceWorkers: 'block', viewport: { width: 1728, height: 1105 } });
  page.setDefaultTimeout(4500);
  const events = [], errors = [], writes = [];
  let inFlight = 0;
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  page.on('pageerror', err => errors.push(err.message));
  await page.addInitScript(() => {
    window.EventSource = class extends EventTarget {
      constructor() { super(); window.mockSource = this; }
    };
  });
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url()), p = url.pathname;
    if (url.origin !== origin) return route.abort();
    if (p === '/') return route.fulfill({ path: path.join(root, 'index.html') });
    if (p.startsWith('/js/') || p === '/styles.css' || p === '/app.js') {
      return route.fulfill({ path: path.join(root, p) });
    }
    if (!p.startsWith('/api/')) return route.abort();
    if (p === '/api/app/heartbeat') return route.fulfill({ json: {} });
    const method = req.method();
    if (method !== 'GET') {
      const body = req.postDataJSON();
      writes.push({ method, p, body });
      events.push(p + ':' + method);
      if (!((p === locks && method === 'DELETE') || (p === bulk && method === 'POST'))) {
        errors.push('Unexpected mutation: ' + method + ' ' + p);
        return route.abort();
      }
      if (++inFlight !== 1) errors.push('Concurrent mutations');
      try {
        if (db.mutate) return await db.mutate(route, body, writes.length);
        const initial = db.items.length;
        db.items = db.items.filter(row => p === locks && (row.domain !== body.domain || row.askey !== body.askey));
        const count = initial - db.items.length;
        return await route.fulfill({ json: { ok: true, restarted: false, changed: count > 0,
          ...(p === bulk ? { count } : {}) } });
      } finally { inFlight--; }
    }
    if (p === status) {
      events.push('status');
      return db.check ? db.check(route) : route.fulfill({ json: db.status });
    }
    if (p === '/api/ratings') {
      events.push('ratings:' + url.search);
      return db.ratings ? db.ratings(route) : route.fulfill({ json: { total: 326, items: [] } });
    }
    if (p === locks) {
      const query = url.searchParams;
      events.push(query.get('filter') || query.get('askey') ? 'filtered' : 'all');
      const data = snapshot(db, query);
      return db.list ? db.list(route, data) : route.fulfill({ json: data });
    }
    if (p === '/api/engines') return route.fulfill({ json: db.status.engines || { enabled: false, instances: {} } });
    if (p === '/api/pass-first') return route.fulfill({ json: { ok: true, enabled: false, restart_required: false } });
    return route.fulfill({ json: {} });
  });
  await page.goto(origin);
  await page.waitForFunction(() => !!window.mockSource);
  const list = page.waitForResponse(r => new URL(r.url()).pathname === locks);
  await page.locator('.nav-item[data-page=locked]').click();
  await list;
  const button = page.locator('#locked-unlock-all');
  await button.waitFor();
  await page.locator('#page-locked .loading-note').waitFor({ state: 'hidden' });
  const confirm = page.locator('#confirm-ok');
  const feedback = page.locator('#toast-container .toast');
  const submit = async () => {
    await button.click();
    await confirm.click();
  };
  return { page, button, db, confirm, feedback, events, writes, submit };
}

test('Locks: toolbar counts all despite filtering; cancel sends nothing', offline, async t => {
  const { page, button, writes } = await setup(t);
  const reload = page.locator('#locked-reload');
  for (const width of [1728, 800]) {
    await page.setViewportSize({ width, height: 720 });
    const a = await reload.boundingBox(), b = await button.boundingBox();
    assert.ok(a && b && b.x > 0 && b.x + b.width <= width);
    if (width === 1728) assert.ok(Math.abs(a.y - b.y) < 8 && a.x + a.width <= b.x);
  }
  await page.locator('#locked-askey').selectOption('http');
  await page.locator('#locked-counts').filter({ hasText: '1 из 3' }).waitFor();
  assert.equal((await button.innerText()).trim(), 'Разлочить все (3)');
  await button.click();
  await page.locator('#confirm-ok').waitFor();
  const text = await page.locator('#confirm-text').innerText();
  assert.match(text, /3/);
  assert.match(text, /авто/i);
  assert.match(text, /фильтр|скрыт/i);
  await page.locator('#confirm-cancel').click();
  await page.locator('#locked-unlock-all:enabled').waitFor();
  assert.deepEqual(writes, []);
});

test('Locks: zero, malformed count and failed refresh cannot enable destructive action', offline, async t => {
  const { page, button, db, writes } = await setup(t, { items: [] });
  assert.equal(await button.isDisabled(), true);
  db.items = structuredClone(rows);
  const reload = async () => {
    const response = page.waitForResponse(r => new URL(r.url()).pathname === locks);
    await page.locator('#locked-reload').click();
    await response;
    await page.locator('#page-locked .loading-note').waitFor({ state: 'hidden' });
  };
  await reload();
  await page.locator('#locked-unlock-all:enabled').waitFor();
  for (const total of [undefined, '3', -1, 1.5]) {
    db.list = (route, data) => route.fulfill({ json: { ...data, counts: { total } } });
    await reload();
    assert.equal(await button.isDisabled(), true);
  }
  db.list = route => route.fulfill({ status: 503, json: { ok: false, error: 'unavailable' } });
  await reload();
  assert.equal(await button.isDisabled(), true);
  assert.deepEqual(writes, []);
});

for (const split of [false, true]) {
  test('Locks legacy: serial DELETE with fresh status per row; duplicate clicks, filters; split=' + split, offline, async t => {
    const { page, button, writes, events, db, confirm } = await setup(t, { status: stopped(split) });
    await page.locator('#locked-filter').fill('beta');
    await page.locator('#locked-counts').filter({ hasText: '1 из 3' }).waitFor();
    events.length = 0;
    await button.evaluate(b => { b.click(); b.click(); });
    await confirm.waitFor();
    assert.equal(writes.length, 0);
    assert.ok(events.includes('all'));
    events.push('confirm');
    await confirm.evaluate(b => { b.click(); b.click(); });
    await page.locator('#locked-counts').filter({ hasText: '0 из 0' }).waitFor();
    assert.deepEqual(writes, rows.map(row => ({ method: 'DELETE', p: locks, body: key(row) })));
    assert.equal(db.items.length, 0);
    assert.equal(await button.isDisabled(), true);
    let at = events.indexOf('confirm');
    assert.deepEqual(events.filter(x => x.startsWith('ratings:')), ['ratings:?limit=1']);
    assert.ok(events.indexOf('ratings:?limit=1') > events.indexOf('all', at));
    assert.ok(events.indexOf('ratings:?limit=1') < events.indexOf(locks + ':DELETE'));
    for (let n = 0; n < rows.length; n++) {
      const next = events.indexOf(locks + ':DELETE', at + 1);
      assert.ok(next > at && events.slice(at + 1, next).includes('status'), JSON.stringify(events));
      at = next;
    }
    assert.ok(events.slice(at + 1).includes('all'));
    assert.equal(await page.locator('#locked-filter').inputValue(), 'beta');
  });
}

for (const total of [3000, 3001, undefined, '326', -1, 'offline']) {
  test('Locks legacy: verify history size before deleting, total=' + total, offline, async t => {
    const { events, writes, submit, feedback, db } = await setup(t, {
      ratings: route => total === 'offline' ? route.fulfill({ status: 503, json: { ok: false, error: 'ratings offline' } })
        : route.fulfill({ json: { total, items: [] } }),
    });
    await submit();
    await feedback.first().waitFor();
    assert.deepEqual(events.filter(x => x.startsWith('ratings:')), ['ratings:?limit=1']);
    if (total === 3000) {
      assert.equal(writes.length, rows.length);
      assert.equal(db.items.length, 0);
    } else {
      assert.deepEqual(writes, []);
      assert.deepEqual(db.items, rows);
      assert.match(await feedback.first().innerText(), /рейтинг|ratings/i);
    }
  });
}

test('Locks: stale row, manual and bulk controls disabled until slow post-delete refresh completes', offline, async t => {
  const { page, button, db, submit, writes } = await setup(t);
  let release, emptyReads = 0;
  const blocked = new Promise(resolve => { release = resolve; });
  db.list = async (route, data) => {
    if (data.counts.total === 0 && ++emptyReads === 2) await blocked;
    await route.fulfill({ json: data });
  };
  await submit();
  try {
    await page.locator('#toast-container .success').waitFor();
    await page.locator('#page-locked .loading-note').waitFor();
    assert.equal(await button.isDisabled(), true);
    assert.equal(await page.locator('#locked-new-apply').isDisabled(), true);
    assert.equal(await page.locator('#locked-body button:enabled').count(), 0);
    await button.evaluate(b => b.click());
    assert.equal(await page.locator('#confirm-ok').isVisible(), false);
  } finally { release(); }
  await page.locator('#locked-counts').filter({ hasText: '0 из 0' }).waitFor();
  assert.equal(writes.length, rows.length);
  assert.equal(await button.isDisabled(), true);
  assert.equal(await page.locator('#locked-new-apply').isEnabled(), true);
});

for (const outcome of ['running', 'starting', 'stale-pid', 'secondary', 'ambiguous-split', 'unknown', 'offline']) {
  test('Locks legacy refuses unsafe or ambiguous status: ' + outcome, offline, async t => {
    const { page, button, db, confirm, feedback, writes } = await setup(t);
    const split = stopped(true);
    Object.assign(split.engines.instances.games, { enabled: true, running: true, pid: 987 });
    db.status = {
      running: running(),
      starting: { ...stopped(), phase: 'starting' },
      'stale-pid': { ...stopped(), pid: 444 },
      secondary: split,
      'ambiguous-split': { ...stopped(), engines: { enabled: true, primary: 'general', instances: {} } },
      unknown: {},
      offline: stopped(),
    }[outcome];
    if (outcome === 'offline') db.check = route => route.fulfill({ status: 503, json: { ok: false, error: 'status unavailable' } });
    await button.click();
    await page.locator('#confirm-ok:visible, #toast-container .toast:visible').first().waitFor();
    assert.equal(await confirm.isVisible(), false);
    await feedback.first().waitFor();
    assert.match(await feedback.first().innerText(), /останов|движ|провер|статус|недоступ|status/i);
    assert.deepEqual(writes, []);
    assert.deepEqual(db.items, rows);
    assert.equal(await page.locator('#toast-container .success').count(), 0);
  });
}

for (const issue of ['started', 'delete-error', 'still-locked', 'verification-error']) {
  test('Locks legacy: partial or unverifiable result never reports all clear: ' + issue, offline, async t => {
    const { page, db, feedback, writes, submit, events } = await setup(t);
    db.mutate = async (route, body, n) => {
      if (issue === 'delete-error' && n === 2) {
        return route.fulfill({ status: 500, json: { ok: false, error: 'write failed' } });
      }
      if (issue !== 'still-locked' || n !== 1) {
        db.items = db.items.filter(row => row.domain !== body.domain || row.askey !== body.askey);
      }
      if (issue === 'started') db.status = running();
      if (issue === 'verification-error' && n === rows.length) {
        db.list = r => r.fulfill({ status: 503, json: { ok: false, error: 'read failed' } });
      }
      return route.fulfill({ json: { ok: true, changed: true, restarted: false } });
    };
    await submit();
    await feedback.first().waitFor();
    assert.equal(await page.locator('#toast-container .success').count(), 0);
    assert.match(await feedback.allTextContents().then(xs => xs.join(' ')),
      /част|оста|не |ошиб|провер|failed|сбой|останов|движ/i);
    assert.equal(writes.length, issue === 'started' ? 1 : issue === 'delete-error' ? 2 : 3);
    assert.ok(events.slice(events.lastIndexOf(locks + ':DELETE') + 1).includes('all'));
    if (issue !== 'verification-error') {
      await page.locator('#locked-counts').filter({ hasText: 'из ' + db.items.length }).waitFor();
    }
  });
}

for (const modern of [false, true]) {
  test('Locks: user starts the engine while confirmation is open, bulk=' + modern, offline, async t => {
    const { button, confirm, db, feedback, writes } = await setup(t, { bulk: modern });
    await button.click();
    await confirm.waitFor();
    db.status = running();
    await confirm.click();
    await feedback.first().waitFor();
    assert.match(await feedback.first().innerText(), /останов|движ/i);
    assert.deepEqual(writes, []);
  });

  test('Locks: stale confirmation cannot remove changed strategy, bulk=' + modern, offline, async t => {
    const { button, confirm, db, feedback, writes } = await setup(t, { bulk: modern });
    await button.click();
    await confirm.waitFor();
    db.items[0].strategy++;
    await confirm.click();
    await feedback.first().waitFor();
    assert.equal(writes.length, 0);
  });
}

for (const scenario of ['stopped', 'running', 'post-error', 'unverified']) {
  test('Locks bulk contract, exact scope and no repeated mutations: ' + scenario, offline, async t => {
    const active = scenario === 'running';
    const { page, button, confirm, feedback, writes, db, events } = await setup(t, {
      status: active ? running() : stopped(true), bulk: true,
    });
    if (scenario === 'post-error') {
      db.mutate = route => route.fulfill({ status: 503, json: { ok: false, error: 'bulk failed' } });
    } else if (scenario === 'unverified') {
      db.mutate = route => route.fulfill({ json: { ok: true, changed: true, count: rows.length, restarted: false } });
    }
    await page.locator('#locked-askey').selectOption('http');
    await page.locator('#locked-counts').filter({ hasText: '1 из 3' }).waitFor();
    events.length = 0;
    await button.click();
    if (active) {
      await feedback.first().waitFor();
      assert.equal(await confirm.isVisible(), false);
      assert.deepEqual(writes, []);
      return;
    }
    await confirm.waitFor();
    assert.deepEqual(writes, []);
    assert.ok(events.includes('all'));
    events.push('confirm');
    await confirm.click();
    await feedback.first().waitFor();
    assert.deepEqual(writes, [{ method: 'POST', p: bulk,
      body: { items: rows.map(identity) } }]);
    const at = events.indexOf(bulk + ':POST');
    assert.equal(events.some(x => x.startsWith('ratings:')), false);
    assert.ok(events.slice(events.indexOf('confirm') + 1, at).includes('all'));
    assert.ok(events.slice(at + 1).includes('all'));
    if (scenario === 'post-error' || scenario === 'unverified') {
      assert.equal(await page.locator('#toast-container .success').count(), 0);
    } else {
      await page.locator('#locked-counts').filter({ hasText: '0 из 0' }).waitFor();
      assert.equal(await button.isDisabled(), true);
    }
  });
}
