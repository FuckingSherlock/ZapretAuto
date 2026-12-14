'use strict';

// node --test tests/test_ratings_web.cjs (Playwright + Chromium).
// Сетевые запросы перехватываются: приложение и его история не затрагиваются.
const assert = require('node:assert/strict');
const path = require('node:path');
const { test } = require('node:test');
const { existsSync } = require('node:fs');
let chromium;
try { ({ chromium } = require('playwright')); } catch { /* Optional browser suite. */ }

const root = path.join(__dirname, '../src/orch/ui/static');
const key = 'zapretauto.ratings.recent.v1';
const row = (domain, successes, failures = 0) => ({
  domain, entries: [{ strategy: 1, successes, failures }],
});

test('поиск → общий список → новый запуск → очистка в рейтингах', {
  skip: !chromium || !existsSync(chromium.executablePath()),
}, async (t) => {
  const browser = await chromium.launch({ executablePath: chromium.executablePath() });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(4000);
  const top = Array.from({ length: 100 }, (_, i) => row('item-' + i, 1000 - i));
  const voice = row('discord voice', 3, 3000);
  const media = row('discord.media', 4);
  const other = row('other', 1);
  let history = [...top, voice, media, other];
  let lastQuery;
  await page.route('**/*', async (route) => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    if (pathname === '/app.js') {
      return route.fulfill({ contentType: 'text/javascript', body: `
        import { initRatings, reloadRatings } from './js/pages/ratings.js';
        document.querySelector('#page-ratings').classList.remove('hidden');
        initRatings();
        await reloadRatings();
      ` });
    }
    if (pathname === '/api/ratings') {
      lastQuery = searchParams;
      const q = (searchParams.get('q') || '').toLowerCase();
      const matches = history.filter(r => r.domain.includes(q));
      const include = searchParams.getAll('include');
      const rows = matches.filter((r, i) => i < +searchParams.get('limit') || include.includes(r.domain));
      return route.fulfill({ json: { rows, total: history.length, matched: matches.length } });
    }
    if (pathname === '/api/history' && request.method() === 'DELETE') {
      const { domain } = request.postDataJSON();
      assert.equal(domain, 'discord voice');
      history = history.filter(r => r.domain !== domain);
      return route.fulfill({ json: { ok: true } });
    }
    if (pathname === '/') return route.fulfill({ path: path.join(root, 'index.html') });
    if (pathname.startsWith('/js/') || pathname === '/styles.css') {
      return route.fulfill({ path: path.join(root, pathname) });
    }
    return route.abort();
  });
  const filter = page.locator('#ratings-filter');
  const cells = page.locator('#ratings-body .row-main .mono-cell');
  const saved = () => page.evaluate(k => JSON.parse(localStorage.getItem(k)), key);
  const waitRows = n => page.waitForFunction(count =>
    document.querySelectorAll('#ratings-body .row-main').length === count, n);

  await page.goto('http://ratings.test/');
  await waitRows(100);
  await filter.fill(' DISCORD ');
  await waitRows(2);
  assert.deepEqual(await cells.allTextContents(), ['discord.media', 'discord voice']);
  assert.deepEqual(await saved(), ['discord voice', 'discord.media']);
  await filter.fill('');
  await waitRows(102);
  assert.deepEqual(lastQuery.getAll('include'), ['discord voice', 'discord.media']);
  assert.equal((await cells.allTextContents()).includes('other'), false);

  voice.entries.push({ strategy: 2, successes: 2, failures: 0 });
  await page.reload();
  await waitRows(102);
  assert.deepEqual((await cells.allTextContents()).slice(-2), ['discord voice', 'discord.media']);
  assert.equal(await page.locator('#ratings-body .row-main').nth(100).locator('td').nth(3).innerText(), '5');
  await page.locator('#ratings-body .row-main').nth(100).locator('.btn-ghost').click();
  await page.locator('#confirm-ok').click();
  await waitRows(101);
  assert.deepEqual(await saved(), ['discord.media']);
  assert.equal(await page.locator('#ratings-clear-all').count(), 0);
  // Имитируем внешний сброс: «Обновить» должно забыть пропавшие домены.
  history = [];
  await page.locator('#ratings-reload').click();
  await page.waitForFunction(() => document.querySelector('#ratings-counts').textContent.endsWith(': 0'));
  assert.equal(await saved(), null);

  // Не доверяем данным профиля: дубли, длина, лимит числа и байтов.
  await page.evaluate(k => localStorage.setItem(k, JSON.stringify([
    null, {}, 'a'.repeat(254), 'discord voice', 'discord voice',
    ...Array.from({ length: 110 }, (_, i) => i + 'ё'.repeat(100)),
  ])), key);
  await page.reload();
  await page.waitForFunction(() => document.querySelector('#ratings-counts').textContent.endsWith(': 0'));
  assert.equal(lastQuery.getAll('include')[0], 'discord voice');
  assert.equal(lastQuery.getAll('include').filter(d => d === 'discord voice').length, 1);
  assert.ok(lastQuery.toString().length <= 6010);
  assert.equal(await saved(), null);
  await page.evaluate(k => localStorage.setItem(k, JSON.stringify(
    Array.from({ length: 110 }, (_, i) => 'example-' + i),
  )), key);
  await page.reload();
  await page.waitForFunction(() => document.querySelector('#ratings-counts').textContent.endsWith(': 0'));
  assert.equal(lastQuery.getAll('include').length, 100);
  assert.equal(await saved(), null);
});
