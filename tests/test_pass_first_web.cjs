'use strict';

// Full renderer and router, synthetic SSE, all requests intercepted. No driver or network.
const assert = require('node:assert/strict');
const path = require('node:path');
const { test } = require('node:test');
const { existsSync } = require('node:fs');
let chromium;
try { ({ chromium } = require('playwright')); } catch { /* Optional browser suite. */ }
const offline = { skip: !chromium || !existsSync(chromium.executablePath()) };
const root = process.env.ZAPRET_UI_STATIC || path.join(__dirname, '../src/orch/ui/static');
const origin = 'https://pass-first.test';
const single = { enabled: false, primary: null, instances: {} };
const split = running => ({ enabled: true, primary: 'general', instances: {
  general: { enabled: true, running, pid: running ? 100 : null },
  games: { enabled: true, running, pid: running ? 200 : null },
} });
const navigate = (page, name) => page.locator('.nav-item[data-page="' + name + '"]').click();
const settled = page => page.waitForFunction(() => window.mockSource &&
  document.querySelector('#pass-first-status').dataset.state !== 'pending' &&
  document.querySelector('#engineState-games').textContent !== 'Загрузка…');
const emit = (page, status) => page.evaluate(s =>
  window.mockSource.dispatchEvent(new MessageEvent('status', { data: JSON.stringify(s) })), status);

async function setup(t, overrides = {}, engineData = single) {
  const browser = await chromium.launch({ executablePath: chromium.executablePath() });
  t.after(() => browser.close());
  const page = await browser.newPage({ serviceWorkers: 'block', viewport: { width: 1728, height: 1105 } });
  await page.addInitScript(() => {
    window.EventSource = class extends EventTarget {
      constructor() { super(); window.mockSource = this; }
    };
  });
  page.setDefaultTimeout(5000);
  const writes = [], errors = [];
  page.on('pageerror', err => errors.push(err.message));
  t.after(() => assert.deepEqual(errors, []));
  const cfg = { ok: true, enabled: false, restart_required: false,
    runtime: 'off', active_instances: { single: false }, unsupported_instances: [], ...overrides };
  await page.route('**/*', async route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== origin) return route.abort();
    const p = url.pathname;
    if (p === '/') return route.fulfill({ path: path.join(root, 'index.html') });
    if (p.startsWith('/js/') || p === '/styles.css' || p === '/app.js') {
      return route.fulfill({ path: path.join(root, p) });
    }
    if (!p.startsWith('/api/')) return route.abort();
    if (p === '/api/app/heartbeat') return route.fulfill({ json: {} });
    if (req.method() !== 'GET') writes.push([req.method(), p, req.postDataJSON()]);
    if (p === '/api/status') return route.fulfill({ json: { running: !!engineData?.instances?.general?.running } });
    if (p === '/api/engines') return engineData
      ? route.fulfill({ json: engineData })
      : route.fulfill({ status: 503, json: { ok: false, error: 'unavailable' } });
    if (p === '/api/engines/games/enable') {
      const { enabled } = req.postDataJSON();
      return route.fulfill({ json: { ok: true, engine: { enabled, running: enabled }, persisted: true } });
    }
    if (p === '/api/pass-first') {
      if (req.method() === 'PUT') {
        cfg.enabled = req.postDataJSON().enabled;
        cfg.restart_required = true;
      }
      return route.fulfill({ json: cfg });
    }
    if (p === '/api/engine/restart') {
      cfg.restart_required = false;
      cfg.runtime = cfg.enabled ? 'on' : 'off';
      cfg.active_instances = { single: cfg.enabled };
    }
    return route.fulfill({ json: {} });
  });
  await page.goto(origin);
  await settled(page);
  const toggle = page.getByRole('switch', { name: 'Pass First' });
  const status = page.locator('#pass-first-status');
  const retry = page.locator('#pass-first-retry');
  const game = page.getByRole('switch', { name: 'Игровой фильтр' });
  return { page, toggle, status, retry, writes, cfg, game };
}

for (const [mode, engines, reason] of [
  ['single', single, /Один общий движок/],
  ['split', split(true), /работает/],
  ['stopped', split(false), /остановлен/],
  ['failed', null, /недоступен/],
  ['missing games', { ...split(true), instances: { general: split(true).instances.general } }, /Нет игрового экземпляра/],
]) {
  test('Status card: adjacent, independent controls on desktop and narrow windows: ' + mode, offline, async t => {
    const { page, toggle, game, writes } = await setup(t, {}, engines);
    for (const [width, height] of [[1728, 1105], [800, 600], [720, 480]]) {
      await page.setViewportSize({ width, height });
      assert.equal(await page.locator('#orch-status-card [role=switch]').count(), 2);
      assert.equal(await page.locator('#page-settings #set-pass-first').count(), 0);
      const a = await game.boundingBox(), b = await toggle.boundingBox();
      assert.ok(a && b && a.y === b.y && a.x + a.width < b.x && b.x - a.x <= 250);
      assert.ok(a.x > 0 && b.x + b.width < width && a.y > 0 && a.y + a.height < height);
      assert.match(await page.locator('#engineState-games').textContent(), reason);
      assert.equal(await game.isEnabled(), !!engines?.instances?.games);
      assert.equal(await game.isChecked(), !!engines?.instances?.games?.enabled);
      assert.equal(await toggle.isEnabled(), true);
    }
    assert.deepEqual(writes, []);
    await toggle.click();
    await page.waitForSelector('#set-pass-first[aria-checked=true]:enabled');
    assert.deepEqual(writes, [['PUT', '/api/pass-first', { enabled: true }]]);
    if (mode === 'failed') {
      await page.route(origin + '/api/engines', route => route.fulfill({ json: split(true) }));
      await page.locator('#engines-retry').click();
      await page.waitForSelector('#engineToggle-games:enabled');
      assert.equal(await toggle.isChecked(), true);
    }
  });
}

test('Games uses its own endpoint, follows SSE, and loses availability without hiding Pass First', offline, async t => {
  const { page, toggle, game, writes } = await setup(t, { enabled: true }, split(true));
  await game.click();
  await page.waitForSelector('#engineToggle-games[aria-checked=false]:enabled');
  assert.deepEqual(writes, [['POST', '/api/engines/games/enable', { enabled: false, persist: true }]]);
  await emit(page, { engines: single });
  assert.equal(await game.isDisabled(), true);
  assert.equal(await toggle.isChecked(), true);
  await emit(page, { engines: split(true) });
  assert.equal(await game.isEnabled(), true);
  assert.equal(await game.isChecked(), true);
  assert.equal(writes.length, 1);
});

test('Pass First: own saved setting, no change to probes or games, restart only on confirmation', offline, async t => {
  const { page, toggle, status, writes } = await setup(t);
  assert.equal(await toggle.isChecked(), false);
  const hint = await page.locator('#pass-first-hint').textContent();
  assert.match(hint, /TCP \(RST\) до ответа.*того же процесса.*15 с.*один повтор к той же цели/);
  assert.match(hint, /TCP с известным PID, именем цели и двусторонним захватом/);
  assert.match(hint, /Молчание не считается отказом.*UDP.*неизвестный PID.*односторонние профили работают штатно/);
  assert.match(await page.locator('#pass-first-scope:visible').textContent(), /Только TCP · UDP штатно/);
  await page.locator('#pass-first-label').click();
  await page.waitForSelector('#set-pass-first[aria-checked=true]:enabled');
  assert.match(await status.textContent(), /Сейчас: выкл\. Сохранено: вкл\..*перезапустите движок/);
  assert.deepEqual(writes, [['PUT', '/api/pass-first', { enabled: true }]]);
  await page.reload();
  await settled(page);
  assert.equal(await toggle.isChecked(), true);
  assert.match(await status.textContent(), /перезапустите движок/);
  await navigate(page, 'settings');
  await page.locator('#btn-engine-restart').click();
  await page.locator('#confirm-cancel').click();
  assert.equal(writes.length, 1);
  await page.locator('#btn-engine-restart').click();
  await page.locator('#confirm-ok').click();
  await page.waitForFunction(() => document.querySelector('#pass-first-status').textContent === 'Сейчас: вкл. Сохранено: вкл.');
  assert.deepEqual(writes[1].slice(0, 2), ['POST', '/api/engine/restart']);
  await navigate(page, 'orchestrator');
  await toggle.press('Space');
  await page.waitForSelector('#set-pass-first[aria-checked=false]:enabled');
  assert.match(await status.textContent(), /Сейчас: вкл\. Сохранено: выкл\..*перезапустите движок/);
  assert.deepEqual(writes[2], ['PUT', '/api/pass-first', { enabled: false }]);
  assert.equal(writes.length, 3);
});

test('Pass First: failed save keeps the confirmed choice; retry reads the backend, never rewrites', offline, async t => {
  const { page, toggle, status, retry, writes } = await setup(t, { enabled: true });
  await page.route(origin + '/api/pass-first', route => route.fulfill({
    status: 500, json: { detail: 'write failed' }
  }), { times: 1 });
  await toggle.click();
  await retry.waitFor();
  assert.equal(await toggle.isChecked(), true);
  assert.equal(await toggle.isEnabled(), false);
  assert.match(await status.textContent(), /не подтверждено.*write failed/);
  await retry.click();
  await page.waitForSelector('#set-pass-first[aria-checked=true]:enabled');
  assert.deepEqual(writes, []);
});

test('Pass First: missing backend data must not look like a confirmed OFF', offline, async t => {
  const { toggle, status, retry, writes } = await setup(t, { enabled: undefined });
  assert.equal(await toggle.isEnabled(), false);
  assert.equal(await retry.isVisible(), true);
  assert.match(await status.textContent(), /неизвестно/);
  assert.deepEqual(writes, []);
});

test('Pass First: revisiting Settings during a save cannot clobber it with an older GET', offline, async t => {
  const { page, toggle, status } = await setup(t);
  let release;
  const response = new Promise(resolve => { release = resolve; });
  let requests = 0;
  await page.route(origin + '/api/pass-first', async route => {
    requests++;
    await response;
    await route.fulfill({ json: { data: { enabled: true, restart_required: false } } });
  });
  await toggle.click();
  assert.equal(await toggle.isEnabled(), false);
  await navigate(page, 'settings');
  await navigate(page, 'orchestrator');
  release();
  await page.waitForSelector('#set-pass-first[aria-checked=true]:enabled');
  assert.equal(requests, 1);
  assert.equal(await status.textContent(), 'Сейчас: неизвестно. Сохранено: вкл.');
  assert.equal(await page.locator('#pass-first-scope').isVisible(), false);
  assert.doesNotMatch(await page.locator('[for=set-pass-first]').getAttribute('title'), /UDP/);
});

test('Pass First: legacy and unavailable API never claim UDP behavior or effective state', offline, async t => {
  const { page, toggle, status, retry, writes } = await setup(t, {
    enabled: false, restart_required: true, runtime: undefined, active_instances: undefined,
    unsupported_instances: undefined,
  });
  assert.match(await status.textContent(), /^Сейчас: неизвестно\. Сохранено: выкл\..*перезапустите движок/);
  assert.equal(await page.locator('#pass-first-scope').isVisible(), false);
  assert.doesNotMatch(await page.locator('#pass-first-hint').textContent(), /UDP/);
  await page.route(origin + '/api/pass-first', route => route.fulfill({
    status: 503, json: { ok: false, error: { message: 'unavailable' } }
  }), { times: 1 });
  await toggle.click();
  await retry.waitFor();
  assert.match(await status.textContent(), /не подтверждено.*Сейчас: неизвестно.*unavailable/);
  assert.equal(await page.locator('#pass-first-scope').isVisible(), false);
  assert.deepEqual(writes, []);
});

test('Pass First: refresh with unchanged primary, mixed and unsupported profiles, unknown and stopped', offline, async t => {
  const { page, cfg, status, toggle, writes } = await setup(t, {
    runtime: 'mixed', enabled: false, restart_required: true, active_instances: { general: true, games: false },
  }, split(true));
  assert.equal(await toggle.isChecked(), false);
  assert.match(await status.textContent(), /разные режимы.*перезапустите движок.*общий: вкл\..*игры: выкл\./);
  const event = { running: true, pid: 100, engines: split(true) };
  await emit(page, event);
  await settled(page);
  let gets = 0;
  page.on('request', req => { if (req.url() === origin + '/api/pass-first') gets++; });
  const refresh = async (payload, current) => {
    Object.assign(cfg, current);
    const response = page.waitForResponse(origin + '/api/pass-first', { timeout: 3000 });
    await emit(page, payload);
    await response;
    await settled(page);
    return status.textContent();
  };
  event.engines.instances.games.pid = 201;
  assert.match(await refresh(event, {
    runtime: 'on', active_instances: { general: true, games: null }, unsupported_instances: ['games'],
  }), /Сейчас: вкл\. Сохранено: выкл\..*игры: нет двустороннего TCP/);
  event.engines.instances.games = { enabled: false, running: false, pid: null };
  assert.match(await refresh(event, {
    runtime: 'unknown', active_instances: { general: null }, unsupported_instances: [],
  }), /Сейчас: неизвестно\. Сохранено: выкл\..*общий: неизвестно/);
  const secondary = { running: false, pid: null, engines: split(true) };
  secondary.engines.instances.general = split(false).instances.general;
  assert.match(await refresh(secondary, {
    runtime: 'unsupported', active_instances: { games: null }, unsupported_instances: ['games'], restart_required: false,
  }), /нет подходящих профилей.*игры: нет двустороннего TCP/);
  assert.equal(await refresh({ engines: split(false) }, {
    runtime: 'stopped', active_instances: {}, unsupported_instances: [],
  }), 'Сейчас: движок остановлен. Сохранено: выкл.');
  const count = gets;
  const reversed = split(false);
  reversed.instances = { games: reversed.instances.games, general: reversed.instances.general };
  await emit(page, { engines: reversed });
  await settled(page);
  assert.equal(gets, count);
  assert.deepEqual(writes, []);
});

test('Pass First: game toggle refreshes effective status even without SSE and never restarts', offline, async t => {
  const { page, game, status, writes, cfg } = await setup(t, {
    runtime: 'on', enabled: false, restart_required: true, active_instances: { general: true, games: null },
    unsupported_instances: ['games'],
  }, split(true));
  assert.match(await status.textContent(), /игры: нет двустороннего TCP/);
  cfg.active_instances = { general: true };
  cfg.unsupported_instances = [];
  await game.click();
  await page.waitForFunction(() => document.querySelector('#pass-first-status').textContent ===
    'Сейчас: вкл. Сохранено: выкл. Для применения перезапустите движок.');
  assert.deepEqual(writes, [['POST', '/api/engines/games/enable', { enabled: false, persist: true }]]);
});

test('Pass First: instance change during PUT queues a fresh GET, never a second write', offline, async t => {
  const { page, toggle, status } = await setup(t, {}, split(true));
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const methods = [];
  await page.route(origin + '/api/pass-first', async route => {
    const method = route.request().method();
    methods.push(method);
    if (method === 'PUT') await pending;
    const started = method === 'GET';
    await route.fulfill({ json: {
      ok: true, enabled: true, restart_required: !started, runtime: started ? 'on' : 'off',
      active_instances: { general: started }, unsupported_instances: [],
    } });
  });
  await toggle.click();
  await emit(page, { engines: { ...split(true), instances: { general: split(true).instances.general } } });
  assert.equal(await toggle.isEnabled(), false);
  release();
  await page.waitForFunction(() => document.querySelector('#pass-first-status').textContent ===
    'Сейчас: вкл. Сохранено: вкл.');
  assert.equal(await status.getAttribute('data-state'), 'saved');
  assert.deepEqual(methods, ['PUT', 'GET']);
});
