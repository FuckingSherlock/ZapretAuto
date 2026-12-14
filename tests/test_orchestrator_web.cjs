'use strict';

// Offline renderer test: real journal UI, synthetic SSE, isolated browser profile.
const assert = require('node:assert/strict');
const path = require('node:path');
const { test } = require('node:test');
const { existsSync } = require('node:fs');
let chromium;
try { ({ chromium } = require('playwright')); } catch { /* Optional browser suite. */ }

const root = path.join(__dirname, '../src/orch/ui/static');
const origin = 'http://orchestrator.test';
const success = host => '[12:00:00] [TLS] ✓ SUCCESS: ' + host + ':443 strategy=1 (1/1)';
const fail = '[12:00:01] [TLS] ✗ FAIL: a.test:443 strategy=1 (1/2)';

const offline = { skip: !chromium || !existsSync(chromium.executablePath()) };

async function journal(t) {
  const browser = await chromium.launch({ executablePath: chromium.executablePath() });
  t.after(() => browser.close());
  const context = await browser.newContext();
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    const p = url.pathname;
    if (p === '/app.js') return route.fulfill({ contentType: 'text/javascript', body: `
      import { initOrchestrator } from './js/pages/orchestrator.js';
      import { initEvents } from './js/events.js';
      window.EventSource = class extends EventTarget {
        constructor() { super(); window.source = this; }
      };
      initOrchestrator();
      await initEvents();
      window.append = lines => {
        for (const line of lines) window.source.dispatchEvent(new MessageEvent('log', {
          data: JSON.stringify({ line })
        }));
      };
    ` });
    if (p.startsWith('/api/')) return route.fulfill({ json: {} });
    if (p === '/') return route.fulfill({ path: path.join(root, 'index.html') });
    if (p.startsWith('/js/') || p === '/styles.css') return route.fulfill({ path: path.join(root, p) });
    return route.abort();
  });

  const open = async () => {
    const page = await context.newPage();
    page.setDefaultTimeout(4000);
    await page.goto(origin);
    await page.waitForFunction(() => !!window.append);
    return page;
  };
  const append = (page, ...lines) => page.evaluate(rows => window.append(rows), lines);
  const headers = page => page.locator('#orch-log .log-group-header');
  const flags = page => headers(page).evaluateAll(els => els.map(el => el.ariaExpanded === 'true'));
  const lines = page => page.locator('#orch-log .log-group-body .ln');
  return { open, append, headers, flags, lines };
}

test('journal: collapsed by default, expand and re-collapse survive restart', offline, async t => {
  const { open, append, headers, flags, lines } = await journal(t);
  let page = await open();
  await append(page, success('a.test'), fail, success('b.test'), success('a.test'));
  assert.deepEqual(await flags(page), [false, false, false]);
  assert.equal(await lines(page).count(), 0);
  await headers(page).first().click();
  assert.deepEqual(await flags(page), [true, false, true]);
  assert.equal(await lines(page).count(), 3); // includes first line received while collapsed
  await append(page, fail);
  assert.equal(await lines(page).count(), 4);
  await page.locator('#orch-filter-clear').click(); // full render from buffer
  assert.deepEqual(await flags(page), [true, false, true]);
  assert.equal(await lines(page).count(), 4);
  await page.close();

  page = await open();
  await append(page, success('b.test'), success('A.TEST'), success('A.TEST'));
  assert.deepEqual(await flags(page), [false, true]);
  await headers(page).last().press('Enter');
  await append(page, success('A.TEST'));
  assert.equal(await lines(page).count(), 0);
  await headers(page).last().press('Space');
  assert.equal(await lines(page).count(), 3);
  await headers(page).last().click();
  await page.close();

  page = await open();
  await append(page, success('a.test'), success('b.test'));
  assert.deepEqual(await flags(page), [false, false]);
});

test('journal: preserve multiword service keys, separate interrupted runs and domain', offline, async t => {
  const { open, append, headers, flags, lines } = await journal(t);
  const voice = '[02:05:21] [DISCORD] ✓ SUCCESS: discord voice strategy=1 (44/44)';
  const voiceFail = '[02:05:22] [DISCORD] ✗ FAIL: discord voice strategy=1 (44/45)';
  const heartbeat = '[02:05:23] [DISCORD] 🔁 лок: discord voice = strategy 1 ×3';
  const domain = success('discord.com');
  const hosts = page => headers(page).locator('.log-group-host').allTextContents();
  let page = await open();
  await append(page, voice, voiceFail, heartbeat, domain, voice, voice);
  assert.deepEqual(await hosts(page), ['discord voice', 'discord.com', 'discord voice']);
  assert.deepEqual(await flags(page), [false, false, false]);
  assert.equal(await page.locator('#orch-log > .ln').count(), 0);
  assert.deepEqual(await headers(page).locator('.group-counts').allTextContents(),
    ['✓1 · ✗1', '✓1 · ✗0', '✓2 · ✗0']);
  assert.equal(await headers(page).first().locator('.locked-tag').textContent(), '🔒 лок ×3');
  await headers(page).last().click();
  assert.deepEqual(await flags(page), [true, false, true]);
  assert.deepEqual(await lines(page).allTextContents(), [voice, voiceFail, heartbeat, voice, voice]);
  assert.equal(await lines(page).locator('.btn-direct-check').count(), 0);
  const udp = page.locator('#log-proto-chips [data-value=other]');
  await udp.click();
  assert.deepEqual(await hosts(page), ['discord voice']);
  assert.deepEqual(await flags(page), [true]);
  assert.equal(await headers(page).first().locator('.locked-tag').textContent(), '🔒 лок ×3');
  assert.deepEqual(await lines(page).allTextContents(), [voice, voiceFail, heartbeat, voice, voice]);
  await udp.click();
  assert.deepEqual(await flags(page), [true, false, true]);
  await page.close();

  page = await open();
  await append(page, domain, voice.replace('discord voice', 'Discord  Voice'), voiceFail,
    '[02:05:24] [DISCORD] 🔒 LOCKED: discord voice = strategy 1',
    '[02:05:25] [DISCORD] 🔓 UNLOCKED: discord voice - re-learning...',
    '[02:05:26] [DISCORD] 🎯 APPLIED: discord voice = strategy 1',
    '[02:05:27] [DISCORD] 🔄 APPLIED: discord voice 1 → 2');
  assert.deepEqual(await flags(page), [false, true]);
  assert.equal(await lines(page).count(), 6);
  await headers(page).last().click();
  await page.close();

  page = await open();
  await append(page, voice, '[INFO] discord voice strategy=1', voice,
    '[02:05:28] [STUN] ✓ SUCCESS: google stun strategy=2',
    '[02:05:29] [UNKNOWN] ✓ SUCCESS: udp 192.0.2.0 strategy=1');
  assert.deepEqual(await hosts(page), ['discord voice', 'discord voice', 'google stun', 'udp 192.0.2.0']);
  assert.deepEqual(await flags(page), [false, false, false, false]);
  assert.deepEqual(await page.locator('#orch-log > .ln').allTextContents(), ['[INFO] discord voice strategy=1']);
});
