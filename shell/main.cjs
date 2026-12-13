'use strict';

// Electron-оболочка ZapretAuto.
// Окно + трей; веб-UI демона грузится по HTTP. Никакого IPC, preload
// и прямого доступа к сервису — только HTTP-запросы к демону.

const { app, shell, BrowserWindow, Tray, Menu, nativeImage } = require('electron');
const path = require('path');
const fs = require('fs');
const { spawn } = require('child_process');

const URL = process.env.ORCH_API_URL || 'http://127.0.0.1:8790/';
const BASE = URL.endsWith('/') ? URL : URL + '/';
const SMOKE = process.argv.includes('--smoke') || process.env.ORCH_SMOKE === '1';

const FROM_DAEMON = process.env.ORCH_SHELL_FROM_DAEMON === '1';
const SHELL_DIR = path.dirname(process.execPath);
const RUNTIME_DIR = path.dirname(SHELL_DIR);
const PACKAGED_ROOT = path.basename(SHELL_DIR).toLowerCase() === 'shell' &&
  path.basename(RUNTIME_DIR).toLowerCase() === '_runtime' ? path.dirname(RUNTIME_DIR) : null;
const PUBLIC_EXE = PACKAGED_ROOT ? path.join(PACKAGED_ROOT, 'ZapretAuto.exe') : null;
// Профиль Chromium демон-оболочки — рядом с демоном (data/shell-profile),
// не в дефолтном пользовательском: демон-экземпляр повышен (UAC) и
// оставляет там файлы с ACL, об которые спотыкается обычный человек-запуск.
if (FROM_DAEMON) {
  app.setPath('userData', path.join(PACKAGED_ROOT || RUNTIME_DIR, 'data', 'shell-profile'));
}

const APP_TITLE = 'ZapretAuto';
const APP_ID = 'dev.zapret.orchestrator';

const log = (...args) => console.log('[shell]', ...args);

// Заглушка между попытками подключения к демону (data-URL, без preload).
const WAITING_PAGE =
  'data:text/html;charset=utf-8,' +
  encodeURIComponent(
    '<!doctype html><html><head><meta charset="utf-8"><title>' +
    APP_TITLE +
    '</title></head>' +
    '<body style="font-family:Segoe UI,system-ui,sans-serif;background:#1e1e1e;color:#ddd;' +
    'display:flex;align-items:center;justify-content:center;height:100vh;margin:0">' +
    '<p>Демон не отвечает, повторяю…</p></body></html>'
  );

// Паузы между повторами: 1/2/4/8 с, дальше каждые 10 с.
const RETRY_DELAYS = [1000, 2000, 4000, 8000];

let win = null;
let tray = null;
let retryTimer = null;
let retryCount = 0;
let engineRunning = null; // последний известный статус движка (null = неизвестен)
let lastSeq;              // предыдущее значение /api/app/show-seq
let daemonAvailable = null; // переходы доступности демона логируем по одному разу

function iconPath(name) {
  return path.join(__dirname, 'assets', name);
}

// Трей-иконка: ICO через nativeImage, при неудаче — PNG-запас (assets/tray.png).
function loadTrayIcon() {
  const ico = nativeImage.createFromPath(iconPath('app.ico'));
  log('tray icon app.ico:', { empty: ico.isEmpty(), size: ico.getSize() });
  if (!ico.isEmpty()) return ico;
  const png = nativeImage.createFromPath(iconPath('tray.png'));
  log('tray icon tray.png:', { empty: png.isEmpty(), size: png.getSize() });
  return png;
}

function scheduleDaemonRetry() {
  if (retryTimer) clearTimeout(retryTimer);
  const delay = retryCount < RETRY_DELAYS.length ? RETRY_DELAYS[retryCount] : 10000;
  retryCount += 1;
  log(`демон не отвечает, повтор №${retryCount} через ${delay / 1000} с`);
  if (win && !win.isDestroyed()) win.loadURL(WAITING_PAGE).catch(() => {});
  retryTimer = setTimeout(() => {
    if (win && !win.isDestroyed()) win.loadURL(URL).catch(() => {});
  }, delay);
}

function createWindow() {
  win = new BrowserWindow({
    width: 1400,
    height: 900,
    minWidth: 1000,
    minHeight: 700,
    show: false,
    autoHideMenuBar: true,
    title: APP_TITLE,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  if (process.platform === 'win32' && PUBLIC_EXE) {
    win.setAppDetails({
      appId: APP_ID,
      appIconPath: PUBLIC_EXE,
      relaunchCommand: `"${PUBLIC_EXE}"`,
      relaunchDisplayName: APP_TITLE,
    });
  }

  const wc = win.webContents;

  wc.setWindowOpenHandler(({ url }) => {
    try {
      const target = new globalThis.URL(url);
      const allowed = target.protocol === 'https:' && target.origin === 'https://github.com' && !target.username && !target.password;
      if (allowed) {
        setImmediate(() => {
          shell.openExternal(target.href).catch((error) => log('не удалось открыть ссылку:', error.message));
        });
      }
    } catch (_error) {
      // Некорректный адрес тоже блокируется.
    }
    return { action: 'deny' };
  });

  wc.on('render-process-gone', (_event, details) => {
    if (!FROM_DAEMON || SMOKE || !win || win.isDestroyed() || win.webContents !== wc) return;
    if (details.reason === 'clean-exit') return;
    log(`рендерер завершился (${details.reason}) — демон перезапустит оболочку`);
    app.exit(1);
  });

  wc.on('did-finish-load', () => {
    const currentURL = wc.getURL();
    // Стартовая пустая страница рендерера — не считаем загрузкой UI.
    if (currentURL === 'about:blank') return;
    const isWaitingPage = currentURL.startsWith('data:');
    if (!isWaitingPage) {
      retryCount = 0;
      if (retryTimer) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
    }
    if (SMOKE) {
      reportSmoke(true);
      return;
    }
    win.show();
  });

  wc.on('did-fail-load', (_event, errorCode, errorDesc, _validatedURL, isMainFrame) => {
    // Падение сабфреймов и отмена навигации (-3, ERR_ABORTED) не считаем сбоем демона.
    if (!isMainFrame || errorCode === -3) return;
    if (SMOKE) {
      reportSmoke(false);
      return;
    }
    log(`сбой загрузки ${URL}: ${errorDesc} (${errorCode})`);
    scheduleDaemonRetry();
  });

  win.on('close', (event) => {
    // Сворачивание в трей: preventDefault + destroy — рендерер умирает,
    // память освобождается, приложение живёт дальше.
    event.preventDefault();
    const w = win;
    win = null;
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    w.destroy();
    log('окно закрыто в трей');
  });

  wc.loadURL(URL).catch(() => {}); // ошибки приходят в did-fail-load
}

function openWindow() {
  if (win && !win.isDestroyed()) {
    win.show();
    win.focus();
    return;
  }
  retryCount = 0;
  createWindow();
}

let smokeReported = false; // защита от повторного отчёта (поздние события до выхода)

async function reportSmoke(loaded) {
  if (smokeReported) return;
  smokeReported = true;
  let title = '';
  try {
    title = loaded ? await win.webContents.executeJavaScript('document.title') : '';
  } catch (_e) {
    title = '';
  }
  console.log(`SMOKE OK url=${URL} loaded=${loaded} title=${title}`);
  app.exit(0);
}

async function postAction(endpoint) {
  // endpoint вида 'api/engine/start' — путь относительно BASE
  log(`POST /${endpoint}`);
  try {
    const r = await fetch(BASE + endpoint, {
      method: 'POST',
      signal: AbortSignal.timeout(3000),
    });
    log(`POST /${endpoint} -> ${r.status}`);
  } catch (e) {
    log(`POST /api/${endpoint} ошибка: ${e.message}`);
  }
}

function exitApp() {
  // Просим демона завершиться; страховка — quit через 2 с, если не ответил.
  log('выход: POST /api/app/exit');
  fetch(BASE + 'api/app/exit', {
    method: 'POST',
    signal: AbortSignal.timeout(2000),
  })
    .catch((e) => log(`демон не ответил на /api/app/exit: ${e.message}`))
    .finally(() => app.quit());
}

function trayMenu() {
  const running = engineRunning === true;
  return Menu.buildFromTemplate([
    { label: 'Открыть', click: () => openWindow() },
    { type: 'separator' },
    {
      label: running ? 'Остановить движок' : 'Запустить движок',
      click: () => postAction(running ? 'api/engine/stop' : 'api/engine/start'),
    },
    { type: 'separator' },
    { label: 'Выход', click: () => exitApp() },
  ]);
}

function applyEngineStatus(running) {
  if (engineRunning === running) return;
  engineRunning = running;
  if (!tray) return;
  const statusText = running ? '● Запущен' : '● Остановлен';
  tray.setToolTip(`${APP_TITLE} — ${statusText}`);
  tray.setContextMenu(trayMenu());
  log('статус движка:', statusText);
}

async function pollDaemon() {
  // Статус движка: GET /api/status, ключи running / phase.
  try {
    const r = await fetch(BASE + 'api/status', { signal: AbortSignal.timeout(3000) });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const j = await r.json();
    applyEngineStatus(!!(j && j.running));
    if (daemonAvailable === false) log('демон снова отвечает');
    daemonAvailable = true;
  } catch (e) {
    if (daemonAvailable !== false) log(`статус недоступен (${e.message})`);
    daemonAvailable = false;
  }

  // Показ окна по запросу демона: GET /api/app/show-seq.
  // Ручки может не быть (404) — тогда просто игнорируем.
  try {
    const r = await fetch(BASE + 'api/app/show-seq', { signal: AbortSignal.timeout(3000) });
    if (r.ok) {
      const j = await r.json();
      const seq = typeof j === 'number' ? j : j != null ? j.seq ?? j.counter ?? j.show_seq ?? j.value : undefined;
      if (typeof seq === 'number') {
        if (lastSeq !== undefined && seq !== lastSeq && !SMOKE) {
          log(`show-seq изменился: ${lastSeq} -> ${seq}, открываю окно`);
          openWindow();
        }
        lastSeq = seq;
      }
    }
  } catch (_e) {
    // Нет ручки или демон недоступен — не считается ошибкой оболочки.
  }
}

function createTray() {
  const icon = loadTrayIcon();
  if (icon.isEmpty()) log('ВНИМАНИЕ: трей-иконка не загрузилась');

  tray = new Tray(icon);
  tray.setToolTip(APP_TITLE);
  tray.setContextMenu(trayMenu());
  // ЛКМ по иконке — открыть окно.
  tray.on('click', () => openWindow());
  log('трей создан');
}

app.setAppUserModelId(APP_ID);

if (!SMOKE && !FROM_DAEMON) {
  // Запуск человеком (закреп/ярлык, без маркера демона). Exe повышен
  // (requireAdministrator): Electron-лок между уровнями целостности
  // зависает на ~20 с в requestSingleInstanceLock — идём в обход лока
  // сразу через HTTP демона. POST ok — окно откроет первый экземпляр
  // (опрос show-seq), мы выходим; POST упал — демон мёртв, поднимаем
  // его сами (мы уже повышены, повторного UAC не будет), демон сам
  // породит свою оболочку с окном.
  const finish = () => app.exit(0); // app.exit, не quit: работает до ready и форс-выход
  log('запуск человеком (не демоном): прошу окно у демона');
  fetch(BASE + 'api/app/show', { method: 'POST', signal: AbortSignal.timeout(3000) })
    .then((r) => {
      if (!r.ok) throw new Error(`status ${r.status}`);
    })
    .catch((e) => {
      // Таймаут — демон жив, но отвечает медленно: второго экземпляра
      // демона не стартуем, просто выходим.
      if (e && (e.name === 'TimeoutError' || e.name === 'AbortError')) {
        log('демон отвечает медленно (таймаут POST) — считаю живым, выхожу');
        return;
      }
      // Демон мёртв (или не ответил): мы повышены (requireAdministrator) —
      // поднимаем демона сами; он порождает свою оболочку и открывает окно.
      try {
        const daemon = PUBLIC_EXE || path.join(RUNTIME_DIR, 'ZapretOrchestrator.exe');
        if (fs.existsSync(daemon)) {
          log('демон не отвечает — запускаю его и выхожу');
          spawn(daemon, [], { detached: true, stdio: 'ignore', cwd: path.dirname(daemon) }).unref();
        } else {
          log(`демона рядом нет (${daemon}) — выхожу`);
        }
      } catch (exc) {
        log(`подъем демона не удался: ${exc}`);
      }
    })
    .finally(() => setTimeout(finish, 600)); // дать spawn'у отпочковаться
  setTimeout(finish, 8000); // страховка при зависшем fetch
} else if (!app.requestSingleInstanceLock()) {
  // Первый экземпляр повышен (запущен демоном с UAC), мы — нет: UIPI режет
  // 'second-instance', поэтому просим окно через HTTP демона. Первый
  // экземпляр опрашивает show-seq каждую 1 с и откроет окно.
  if (SMOKE) {
    log('уже запущен второй экземпляр (smoke) — выходим');
    app.quit();
  } else {
    log('уже запущен второй экземпляр — просим окно через POST /api/app/show');
    fetch(BASE + 'api/app/show', { method: 'POST', signal: AbortSignal.timeout(3000) })
      .catch(() => {})
      .finally(() => app.quit());
    // Страховка от зависшего fetch; двойной quit безопасен.
    setTimeout(() => app.quit(), 4000);
  }
} else {
  app.on('second-instance', () => {
    if (!SMOKE) openWindow();
  });

  // Живём в трее: на закрытие всех окон приложение не завершаем.
  app.on('window-all-closed', () => {});

  app.whenReady().then(() => {
    log(`запуск, url=${URL}, smoke=${SMOKE}`);
    createWindow();
    if (!SMOKE) {
      createTray();
      setInterval(pollDaemon, 1000);
      pollDaemon();
    }
  });
}
