'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { readFileSync } = require('node:fs');
const hostPath = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const path = hostPath.win32;
const source = readFileSync(hostPath.join(__dirname, '../shell/main.cjs'), 'utf8');
const install = 'C:\\Games Assist\\ZapretAuto';
const launcher = path.join(install, 'ZapretAuto.exe');
const shell = path.join(install, '_runtime', 'shell', 'ZapretAuto.UI.exe');
const daemonUrl = 'http://127.0.0.1:49152/';

async function startFakeElectron() {
  const state = { windows: [], requests: [], exits: [], external: [], paths: new Map(), seq: 0 };
  const app = new EventEmitter();
  Object.assign(app, {
    setPath: (name, value) => state.paths.set(name, value),
    setAppUserModelId: () => {},
    requestSingleInstanceLock: () => true,
    whenReady: () => Promise.resolve(),
    exit: (code) => state.exits.push(code),
  });
  class BrowserWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = new EventEmitter();
      this.webContents.loadURL = async (url) => { this.url = url; };
      this.webContents.setWindowOpenHandler = (handler) => { this.openRequest = handler; };
      state.windows.push(this);
    }
    setAppDetails(details) { this.appDetails = details; }
    isDestroyed() { return this.destroyed === true; }
    destroy() { this.destroyed = true; }
    show() {}
    focus() {}
  }
  class Tray extends EventEmitter {
    setToolTip() {}
    setContextMenu() {}
  }
  const modules = {
    electron: {
      app, BrowserWindow, Tray,
      shell: { openExternal: async (url) => { state.external.push(url); } },
      Menu: { buildFromTemplate: (entries) => entries },
      nativeImage: { createFromPath: () => ({ isEmpty: () => false, getSize: () => ({}) }) },
    },
    path,
    fs: { existsSync: (file) => file === launcher },
    child_process: { spawn: () => assert.fail('второй демон запущен') },
  };
  runInNewContext(source, {
    __dirname: path.join(path.dirname(shell), 'resources', 'app.asar'),
    process: {
      argv: [shell], platform: 'win32', execPath: shell,
      env: { ORCH_SHELL_FROM_DAEMON: '1', ORCH_API_URL: daemonUrl },
    },
    require: (name) => modules[name],
    console: { log: () => {} },
    AbortSignal,
    URL,
    setImmediate,
    fetch: async (url) => {
      state.requests.push(url);
      return { ok: true, json: async () => ({ running: true, seq: state.seq }) };
    },
    setInterval: (callback) => { state.poll = callback; },
  });
  await new Promise(setImmediate);
  return state;
}

test('после закрытия в трей запрос демона открывает новое окно по тому же API', async () => {
  const state = await startFakeElectron();
  const [first] = state.windows;
  assert.equal(first.url, daemonUrl);
  assert.equal(first.appDetails.relaunchCommand, `"${launcher}"`);
  assert.equal(first.appDetails.relaunchDisplayName, 'ZapretAuto');
  assert.equal(state.paths.get('userData'), path.join(install, 'data', 'shell-profile'));

  let prevented = false;
  first.emit('close', { preventDefault: () => { prevented = true; } });
  first.webContents.emit('render-process-gone', {}, { reason: 'killed' });
  assert.equal(prevented, true);
  assert.equal(first.isDestroyed(), true);
  assert.deepEqual(state.exits, []);

  state.seq = 1;
  await state.poll();
  assert.equal(state.windows.length, 2);
  assert.equal(state.windows[1].url, daemonUrl);
  assert.ok(state.requests.includes(daemonUrl + 'api/app/show-seq'));
  first.webContents.emit('render-process-gone', {}, { reason: 'killed' });
  assert.deepEqual(state.exits, []);
});

test('после аварии активного рендерера оболочка восстанавливается отдельно от демона', async () => {
  const state = await startFakeElectron();
  const renderer = state.windows[0].webContents;
  renderer.emit('render-process-gone', {}, { reason: 'clean-exit' });
  assert.deepEqual(state.exits, []);
  renderer.emit('render-process-gone', {}, { reason: 'crashed' });
  assert.deepEqual(state.exits, [1]); // Супервизор поднимет оболочку заново.
  assert.ok(!state.requests.includes(daemonUrl + 'api/app/exit'));
});

test('ссылка на релиз GitHub открывается в браузере без нового окна Electron', async () => {
  const state = await startFakeElectron();
  const window = state.windows[0];
  const release = 'https://github.com/FuckingSherlock/ZapretAuto/releases/tag/v1.0.0';
  for (const url of [
    release,
    'https://github.com.example.org/releases',
    'https://user@github.com/releases',
    'https://github.com:444/releases',
    'http://github.com/releases',
    'blob:https://github.com/test',
    'file:///C:/Windows/explorer.exe',
  ]) {
    assert.equal(window.openRequest({ url }).action, 'deny');
  }
  await new Promise(setImmediate);
  assert.deepEqual(state.external, [release]);
  assert.equal(state.windows.length, 1);
});
