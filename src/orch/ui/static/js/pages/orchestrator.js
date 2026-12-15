// Страница «Оркестратор»: статус обучения, живой лог (SSE), фильтр, главный контрол.

import { $, el, esc, PHASES, debounce } from "../dom.js";
import { engineStart, engineStop, getStatus, resetLearned, probesStatus, probesCheck, probeResultOf, getEngines, engineInstanceSetEnabled } from "../api.js";
import { getPassFirst, putPassFirst } from "../api.js";
import { state, subscribe } from "../events.js";
import { toast, toastError } from "../toast.js";
import { confirmReset } from "../modal.js";

const MAX_LINES = 4000;
// Сохраняем только явные раскрытия. Возраст и позиция группы в буфере
// нестабильны: один и тот же хост может встретиться несколькими сериями.
const EXPANDED_HOSTS_KEY = "zapretauto.orchestrator.expanded-hosts.v1";
const expandedHosts = new Set();
const visibleGroups = new Map();
try {
  const saved = JSON.parse(localStorage.getItem(EXPANDED_HOSTS_KEY));
  if (Array.isArray(saved)) {
    for (const host of saved) {
      if (typeof host === "string" && host.trim()) expandedHosts.add(host.trim().toLowerCase());
    }
  }
} catch { /* Пустой или недоступный профиль: всё свёрнуто. */ }

function toggleHost(key) {
  const open = !expandedHosts.has(key);
  if (open) expandedHosts.add(key);
  else expandedHosts.delete(key);
  try {
    if (expandedHosts.size) localStorage.setItem(EXPANDED_HOSTS_KEY, JSON.stringify([...expandedHosts]));
    else localStorage.removeItem(EXPANDED_HOSTS_KEY);
  } catch { /* Без доступа к хранилищу выбор живёт до закрытия окна. */ }
  for (const apply of visibleGroups.get(key) || []) apply(open);
}

/** @type {string[]} полный буфер строк лога */
let fullLines = [];
/** @type {string} текущая домен-фильтр (строкой, lowercase) */
let domainFilter = "";

/** Активные чипы-фильтры лога; mode: any (OR) / all (AND) */
const logFilters = { statuses: new Set(), protos: new Set(), locked: false, mode: "any" };

/** Последняя группа, в том числе свёрнутая (для инкрементального appendLine) */
let lastGroupRef = null;

const logView = () => $("#orch-log");

/**
 * Хост из FAIL-строки лога вида "[TLS] ✗ FAIL: youtube.com:443 strategy=2 (0/1)".
 * Берём токен после "FAIL:" до необязательного ":port" перед " strategy=".
 * @returns {string|null}
 */
export function hostFromFailLine(line) {
  if (!line || !line.includes("✗")) return null;
  const m = line.match(/FAIL:\s*(\S+?)(?::\d+)?(?=\s+strategy=)/);
  return m ? m[1] : null;
}

// Ключ события может быть именем сервиса («discord voice»), не DNS-хостом
// для ⚡. Читаем поле до разделителя события, а не до первого пробела.
const HEARTBEAT_RE = /🔁 лок: (\S.*?) = strategy (?:\d+|\?)(?: ×(\d+))?/;
const GROUP_PATTERNS = [
  /[✗✓] (?:SUCCESS|FAIL): (\S.*?)(?::\d+)? strategy=/,
  /🔒 LOCKED: (\S.*?)(?::\d+)? = strategy/,
  /🔓 UNLOCKED: (\S.*?)(?::\d+)? - /,
  /APPLIED: (\S.*?) (?:= strategy|\d+ → \d+)/,
  HEARTBEAT_RE,
];

export function hostFromLine(line) {
  if (!line) return null;
  for (const pattern of GROUP_PATTERNS) {
    const m = line.match(pattern);
    if (m) return m[1].trim().replace(/[ \t]+/g, " ");
  }
  return null;
}

/** Покраска строки лога: [.proto] — акцент, ✓ — зелёный, ✗ — красный.
 *  К строкам с ✗ FAIL добавляется кнопка «⚡» прямой проверки цели (baseline). */
export function renderLine(line) {
  const isInfo = line.includes("[INFO]");
  const cls = isInfo ? "ln info" : "ln";
  let html = esc(line);
  if (!isInfo) html = html.replace(/\[([A-Z]+)\]/g, '<span class="proto">[$1]</span>');
  html = html.replace(/✓|SUCCESS(?=:)/g, (m) => `<span class="ok">${m}</span>`);
  html = html.replace(/✗|FAIL(?=:)/g, (m) => `<span class="fail">${m}</span>`);
  const failHost = hostFromFailLine(line);
  const btn = failHost
    ? `<button class="btn-direct-check" data-host="${esc(failHost)}" title="Проверить напрямую (baseline): ${esc(failHost)}">⚡</button>`
    : "";
  return `<span class="${cls}">${html}${btn}</span>`;
}

function makeLineEl(line) {
  const span = document.createElement("span");
  span.innerHTML = renderLine(line);
  return span.firstElementChild || span;
}

const PROTO_OTHER_RE = /\[(UDP|QUIC|STUN|DISCORD|WIREGUARD|DNS|MTPROTO|UNKNOWN)\]/;

/** Список предикатов активных фильтров для строки (пустой = фильтров нет) */
function lineChecks(line, lower) {
  const checks = [];
  if (logFilters.statuses.size) {
    checks.push([...logFilters.statuses].some((s) => (s === "success" ? line.includes("✓") : line.includes("✗"))));
  }
  if (logFilters.protos.size) {
    checks.push([...logFilters.protos].some((p) =>
      p === "tls" ? /\[TLS\]/.test(line)
        : p === "http" ? /\[HTTP\]/.test(line)
        : PROTO_OTHER_RE.test(line)));
  }
  if (logFilters.locked) checks.push(line.includes("· лок") || line.includes("🔁 лок:"));
  if (domainFilter) checks.push(lower.includes(domainFilter));
  return checks;
}

/** Соответствует ли строка фильтрам (mode: any = ИЛИ, all = И) */
function matchesFilter(text) {
  const checks = lineChecks(text, text.toLowerCase());
  if (!checks.length) return true;
  return logFilters.mode === "any" ? checks.some(Boolean) : checks.every(Boolean);
}

/** Подряд идущие строки одного домена → группа; прочее закрывает группу. */
function buildGroups(lines) {
  const groups = [];
  for (const line of lines) {
    const host = hostFromLine(line);
    const last = groups[groups.length - 1];
    if (host && last?.host?.toLowerCase() === host.toLowerCase()) last.lines.push(line);
    else groups.push({ host, lines: [line] });
  }
  return groups;
}

export function groupStats(lines) {
  let ok = 0, fail = 0, locked = 0, lockedMarked = false;
  const protos = new Set();
  for (const l of lines) {
    if (l.includes("✓")) ok++;
    if (l.includes("✗")) fail++;
    const lm = l.match(/· лок ×(\d+)/);
    if (lm) locked += parseInt(lm[1], 10);
    else if (l.includes("· лок")) lockedMarked = true;
    // heartbeat-лок раннера «🔁 лок: host = strategy N ×M» — отдельный паттерн
    // (не исход): ×M суммируется в locked, без ×M — просто признак «залочено».
    const hb = l.match(HEARTBEAT_RE);
    if (hb) {
      if (hb[2]) locked += parseInt(hb[2], 10);
      else lockedMarked = true;
    }
    const pm = l.match(/^\[\d{2}:\d{2}:\d{2}\] \[([A-Za-z]+)\]/);
    if (pm) protos.add(pm[1].toUpperCase());
  }
  return { ok, fail, locked, lockedMarked, protos: [...protos] };
}

/** DOM одной группы: заголовок (домен + бейджи) + тело с детьми. Свёрнутые
 *  группы ленивы: дети рендерятся при первом разворачивании. */
function buildGroupEl(group) {
  const key = group.host.trim().toLowerCase();
  const expanded = expandedHosts.has(key);
  const st = groupStats(group.lines);
  const body = el("div", { class: "log-group-body" });
  if (expanded) for (const line of group.lines) body.append(makeLineEl(line));

  const header = el("div", {
    class: "log-group-header",
    role: "button",
    tabindex: "0",
    "aria-expanded": String(expanded),
    title: expanded ? "Свернуть группу" : "Развернуть группу",
  }, [
    el("span", { class: "group-chevron", "aria-hidden": "true", text: "▸" }),
    el("span", { class: "log-group-host mono-cell", text: group.host }),
    el("span", { class: "group-badges" }, [
      ...st.protos.map((p) => el("span", { class: "tag proto-tag", text: p })),
      st.locked || st.lockedMarked
        ? el("span", { class: "tag locked-tag", text: st.locked ? `🔒 лок ×${st.locked}` : "🔒 лок" })
        : null,
      el("span", { class: "group-counts", text: `✓${st.ok} · ✗${st.fail}` }),
    ].filter(Boolean)),
  ]);
  const box = el("div", { class: `log-group${expanded ? "" : " collapsed"}` }, [header, body]);

  const setExpanded = (open) => {
    box.classList.toggle("collapsed", !open);
    header.setAttribute("aria-expanded", String(open));
    header.title = open ? "Свернуть группу" : "Развернуть группу";
    if (!open) body.replaceChildren();
    else if (!body.childNodes.length) {
      for (const line of group.lines) body.append(makeLineEl(line));
    }
  };
  if (!visibleGroups.has(key)) visibleGroups.set(key, []);
  visibleGroups.get(key).push(setExpanded);
  const toggle = () => toggleHost(key);
  header.addEventListener("click", toggle);
  header.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
  });
  return box;
}

/** Запомнить последнюю группу для инкрементального appendLine: счётчики
 *  бейджей берём ПО ГРУППЕ ЦЕЛИКОМ (в DOM они уже отрендерены так же) —
 *  инициализация по одной строке давала смещённые бейджи до rerender. */
function trackLastGroup(boxEl, group) {
  const st = groupStats(group.lines);
  lastGroupRef = {
    host: group.host,
    lines: group.lines,
    body: boxEl.querySelector(".log-group-body"),
    countsEl: boxEl.querySelector(".group-counts"),
    lockedEl: boxEl.querySelector(".locked-tag"),
    counts: { ok: st.ok, fail: st.fail, locked: st.locked, marked: st.lockedMarked },
  };
}

/** Перерисовать весь видимый лог из буфера (фильтры + группировка) */
function rerender() {
  const view = logView();
  const shown = fullLines.filter(matchesFilter);
  view.innerHTML = "";
  visibleGroups.clear();
  lastGroupRef = null;
  if (!shown.length) {
    view.innerHTML = '<span class="ln empty">Лог обучения будет отображаться здесь…</span>';
    updateCounter();
    return;
  }
  const groups = buildGroups(shown);
  const frag = document.createDocumentFragment();
  for (const g of groups) {
    if (!g.host) {
      for (const line of g.lines) frag.append(makeLineEl(line));
      continue;
    }
    frag.append(buildGroupEl(g));
  }
  view.append(frag);
  // Инкрементальный append продолжает и свёрнутую группу.
  const lastG = groups[groups.length - 1];
  const lastBox = view.lastElementChild;
  if (lastG && lastG.host && lastBox && lastBox.classList && lastBox.classList.contains("log-group")) {
    trackLastGroup(lastBox, lastG);
  }
  updateCounter();
}

function updateCounter() {
  const c = $("#orch-log-counter");
  if (!c) return;
  const hasFilters = domainFilter || logFilters.statuses.size || logFilters.protos.size || logFilters.locked;
  const shown = hasFilters ? fullLines.filter(matchesFilter).length : fullLines.length;
  c.textContent = hasFilters
    ? `Показано ${shown} из ${fullLines.length}`
    : (fullLines.length ? `${fullLines.length} строк` : "");
}

/** Дописать строку в буфер и (если прошла фильтр) в DOM */
function appendLine(line) {
  fullLines.push(line);
  if (fullLines.length > MAX_LINES) {
    fullLines = fullLines.slice(-MAX_LINES);
    rerender();
    const view = logView();
    view.scrollTop = view.scrollHeight;
    return;
  }
  if (!matchesFilter(line)) { updateCounter(); return; }

  const view = logView();
  const empty = view.querySelector(".empty");
  if (empty) empty.remove();
  const wasNearBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 60;
  const host = hostFromLine(line);

  if (host && lastGroupRef && lastGroupRef.host.toLowerCase() === host.toLowerCase()) {
    // У свёрнутой группы элементы появятся только при раскрытии.
    lastGroupRef.lines.push(line);
    if (lastGroupRef.body.childNodes.length) lastGroupRef.body.append(makeLineEl(line));
    if (line.includes("✓")) lastGroupRef.counts.ok++;
    if (line.includes("✗")) lastGroupRef.counts.fail++;
    const lm = line.match(/· лок ×(\d+)/);
    if (lm) lastGroupRef.counts.locked += parseInt(lm[1], 10);
    else if (line.includes("· лок")) lastGroupRef.counts.marked = true;
    // heartbeat-лок «🔁 лок: host = strategy N ×M» — тот же счётчик бейджа
    const hb = line.match(HEARTBEAT_RE);
    if (hb) {
      if (hb[2]) lastGroupRef.counts.locked += parseInt(hb[2], 10);
      else lastGroupRef.counts.marked = true;
    }
    lastGroupRef.countsEl.textContent = `✓${lastGroupRef.counts.ok} · ✗${lastGroupRef.counts.fail}`;
    if (lastGroupRef.counts.locked || lastGroupRef.counts.marked) {
      // Бейджа могло не быть при создании группы — создаём на месте (P3 ревью)
      if (!lastGroupRef.lockedEl) {
        lastGroupRef.lockedEl = el("span", { class: "tag locked-tag" });
        lastGroupRef.countsEl.before(lastGroupRef.lockedEl);
      }
      lastGroupRef.lockedEl.textContent = lastGroupRef.counts.locked
        ? `🔒 лок ×${lastGroupRef.counts.locked}`
        : "🔒 лок";
    }
  } else if (host) {
    const group = { host, lines: [line] };
    const boxEl = buildGroupEl(group);
    view.append(boxEl);
    trackLastGroup(boxEl, group);
  } else {
    view.append(makeLineEl(line));
    lastGroupRef = null; // INFO/raw-строка закрывает группу
  }
  if (wasNearBottom) view.scrollTop = view.scrollHeight;
  updateCounter();
}

/* ---------------- Статус ---------------- */

function applyPhase() {
  const box = $("#orch-diagnosis");
  box.dataset.state = state.phase;
  const p = PHASES[state.phase] || PHASES.idle;
  $("#orch-diag-ico").textContent = p.ico;
  $("#orch-diag-text").textContent = p.text;
  for (const li of document.querySelectorAll("#orch-legend li")) {
    li.classList.toggle("active", li.dataset.state === state.phase);
  }
}

/** Топбар-пилюля + главный контрол по статусу движка */
function applyEngineStatus() {
  const st = state.status || {};
  const running = !!st.running;
  const phase = st.phase || (running ? "running" : "stopped");

  const pill = $("#status-pill");
  const dotText = (label, cls) => { pill.className = `status-pill ${cls}`; pill.innerHTML = `<span class="dot">●</span> ${label}`; };
  if (phase === "starting") dotText("Запуск…", "transient");
  else if (phase === "stopping") dotText("Остановка…", "transient");
  else if (running) dotText("Запущен", "running");
  else dotText("Остановлен", "stopped");

  // Кнопка движка — в шапке статус-карточки (топбар держит только пилюлю
  // статуса: запуск/стоп и выход переехали в трей и на страницу)
  const label = phase === "starting" ? "🚀 Запуск…"
    : phase === "stopping" ? "⏳ Остановка…"
    : running ? "🚀 Остановка"
    : "🧠 Запуск";
  const btn = $("#btn-engine-toggle");
  if (btn) {
    btn.disabled = phase === "starting" || phase === "stopping";
    btn.classList.toggle("stop-mode", running && phase !== "stopping");
    btn.textContent = label;
  }

  const meta = [];
  if (st.log_id) meta.push(`Лог: ${st.log_id}`);
  if (st.pid) meta.push(`PID: ${st.pid}`);
  $("#orch-status-meta").textContent = meta.join(" · ");
}

/* ---------------- Экземпляры движка ([engines]) ---------------- */

// Настройка Pass First не зависит от режима экземпляров, статуса games или проб.
// Никакой автоматической перезагрузки движка: PUT подтверждает только сохранение.
let passFirstBusy = false;
let refreshAfterRequest = false;

function showPassFirstScope(confirmed) {
  const hint = $("#pass-first-hint");
  const scope = $("#pass-first-scope");
  if (scope) scope.hidden = !confirmed;
  hint.textContent = confirmed && hint.dataset.tcp ? hint.dataset.tcp : "Тумблер показывает сохранённый выбор.";
  $("#set-pass-first").closest("label").title = hint.textContent;
}

function describePassFirst(data) {
  const { runtime, active_instances: active, unsupported_instances: unsupported } = data;
  const choice = value => value === true ? "вкл." : value === false ? "выкл." : "неизвестно.";
  const states = {
    on: "вкл.", off: "выкл.", stopped: "движок остановлен.",
    mixed: "разные режимы.", unknown: "неизвестно.", unsupported: "нет подходящих профилей.",
  };
  // Старый API сообщает только сохранённый флаг. У него другие правила для UDP.
  const currentApi = typeof runtime === "string" && Object.hasOwn(states, runtime) &&
    active && typeof active === "object" && !Array.isArray(active) && Array.isArray(unsupported) &&
    Object.values(active).every(flag => flag === null || typeof flag === "boolean") &&
    unsupported.every(name => typeof name === "string" && active[name] === null);
  showPassFirstScope(Boolean(currentApi));
  const now = currentApi ? states[runtime] : states.unknown;
  const parts = [`Сейчас: ${now} Сохранено: ${choice(data.enabled)}`];
  if (data.restart_required) parts.push("Для применения перезапустите движок.");
  if (currentApi) {
    for (const [name, flag] of Object.entries(active)) {
      const label = name === "single" ? "общий" : instanceLabel(name);
      if (unsupported.includes(name)) parts.push(`${label}: нет двустороннего TCP.`);
      else if (runtime === "mixed" || runtime === "unknown") parts.push(`${label}: ${choice(flag)}`);
    }
  }
  return parts.join(" ");
}

export async function syncPassFirst(enabled = null) {
  const saving = enabled !== null;
  if (passFirstBusy) {
    if (!saving) refreshAfterRequest = true;
    return;
  }
  const toggle = $("#set-pass-first");
  const status = $("#pass-first-status");
  const retry = $("#pass-first-retry");
  if (!toggle || !status || !retry) return;
  passFirstBusy = true;
  toggle.disabled = true;
  retry.classList.add("hidden");
  status.dataset.state = "pending";
  status.textContent = saving ? "Сохранение…" : "Загрузка…";
  try {
    const result = await (saving ? putPassFirst(enabled) : getPassFirst());
    const data = result?.data ?? result;
    if (data?.ok === false || typeof data?.enabled !== "boolean" || typeof data.restart_required !== "boolean") {
      throw new Error("Состояние Pass First неизвестно.");
    }
    if (saving && data.enabled !== enabled) throw new Error("Получено другое значение.");
    toggle.setAttribute("aria-checked", String(data.enabled));
    toggle.disabled = false;
    status.dataset.state = data.restart_required ? "restart" : "saved";
    status.textContent = describePassFirst(data);
  } catch (err) {
    // У таймаута PUT неизвестен результат: сверяемся чтением, не повторяем запись.
    showPassFirstScope(false);
    const detail = err.payload?.detail;
    status.dataset.state = "error";
    status.textContent = (saving ? "Сохранение не подтверждено. " : "") + "Сейчас: неизвестно. " +
      (typeof detail === "string" ? detail : err.message);
    retry.classList.remove("hidden");
  } finally {
    passFirstBusy = false;
    if (refreshAfterRequest) {
      refreshAfterRequest = false;
      syncPassFirst();
    }
  }
}

/**
 * Модель состояния карточки «Экземпляры движка».
 *
 * Состояние приезжает двумя путями: GET /api/engines (первичная загрузка) и ключ
 * `engines` в SSE status. Для тумблера единственный источник истины — ответ
 * POST /api/engines/{name}/enable.
 *
 * Инвариант: пока по экземпляру идёт запрос enable (enginesState.pending[name]),
 * входящие SSE status НЕ перезаписывают его ряд (ни тумблер, ни статус) —
 * «тумблер кликнут, SSE со старым состоянием пришёл позже» не должен откатить
 * тумблер и не должен показать ложное состояние. После ответа сервера pending
 * снимается, ответ применяется как истина, последующие SSE — как обычно.
 *
 * Переключение по модели «optimistic → подтверждение/откат»: клик сразу ставит
 * тумблер в новое положение и блокирует его на время запроса; при ошибке —
 * откат на предыдущее состояние + toastError.
 */
const enginesState = {
  primary: null,    // имя primary-экземпляра («general»); своего тумблера у него нет
  instances: Object.create(null),
  pending: Object.create(null), // name -> true, пока POST /api/engines/{name}/enable в полёте
  reason: "Загрузка…",
  retry: false,
};
let enginesRevision = 0;
let lastInstanceRuns;

/** Ссылки на DOM рядов: name -> {row, toggle, stateEl, errorEl} */
const engineRowRefs = Object.create(null);

const INSTANCE_LABELS = { general: "общий", games: "игры" };

/** Подпись экземпляра: primary → «общий», games → «игры», иначе имя из конфига. */
function instanceLabel(name, primary) {
  const text = String(name || "");
  if (!text) return "";
  if (primary && text === primary) return INSTANCE_LABELS[text] || "общий";
  return INSTANCE_LABELS[text] || text;
}

/** Текст на тумблере и его подписи — только «Игровой фильтр», без «запущен/остановлен». */
function engineToggleText(name) {
  return ({ games: "Игровой фильтр" })[name] || instanceLabel(name, enginesState.primary) || name;
}

/** Порядок рядов: primary первым, остальные по алфавиту (порядок ответа — не истина). */
function orderedInstanceNames(names, primary) {
  const ordered = [...names].map(String).sort();
  if (primary && ordered.includes(primary)) {
    ordered.splice(ordered.indexOf(primary), 1);
    ordered.unshift(primary);
  }
  return ordered;
}

/** Признак «фича [engines] выключена» в тексте ошибки (400 от ручек /api/engines/*). */
function isEnginesDisabledError(err) {
  const text = String((err && err.message) || err || "").toLowerCase();
  return ["engines].enabled", "engines.enabled", "экземпляры движка выключены", "per-instance"]
    .some((m) => text.includes(m));
}

/** Даже в одиночном режиме сохраняем обе кнопки. Pass First не затрагиваем. */
function unavailableEngines(reason, retry = false) {
  enginesState.instances = Object.create(null);
  enginesState.primary = null;
  enginesState.reason = reason;
  enginesState.retry = retry;
  renderEnginesCard();
}

/**
 * Применить агрегат {enabled, primary, instances} — из GET /api/engines или из
 * SSE status (ключ `engines`). Экземпляры с запросом в полёте пропускаются
 * (инвариант в шапке секции).
 */
function applyEnginesPayload(data) {
  enginesRevision++;
  // У games и других дополнительных экземпляров свой цикл запуска, независимо
  // от PID основного. Не делаем GET на каждое событие или перестановку ключей.
  const runs = JSON.stringify([data?.enabled, data?.primary,
    Object.keys(data?.instances ?? {}).sort().map(name => {
      const inst = data.instances[name];
      return [name, inst?.running, inst?.pid, inst?.log_id];
    }),
  ]);
  if (lastInstanceRuns !== undefined && lastInstanceRuns !== runs) syncPassFirst();
  lastInstanceRuns = runs;
  if (data?.enabled === false) return unavailableEngines("Один общий движок");
  const instances = data?.instances;
  if (data?.enabled !== true || !instances || typeof instances !== "object" ||
      Array.isArray(instances) || !Object.keys(instances).length) {
    return unavailableEngines("Нет данных о движках", true);
  }
  enginesState.primary = data.primary ? String(data.primary) : "general";
  const next = Object.create(null);
  for (const [name, inst] of Object.entries(instances)) {
    next[name] = enginesState.pending[name] ? enginesState.instances[name] : inst;
  }
  enginesState.instances = next;
  enginesState.retry = false;
  enginesState.reason = "";
  if (!Object.hasOwn(instances, "games")) enginesState.reason = "Нет игрового экземпляра";
  else if (enginesState.primary === "games") enginesState.reason = "Управляется общей кнопкой";
  else if (typeof instances.games?.enabled !== "boolean" || typeof instances.games.running !== "boolean") {
    enginesState.reason = "Нет статуса игрового фильтра";
    enginesState.retry = true;
  }
  renderEnginesCard();
}

function buildEngineRow(name) {
  const primary = enginesState.primary;
  // Тумблер только у не-primary экземпляра («games»); primary («general»)
  // управляется мастер-кнопкой «Запуск/Остановка» и тумблера не имеет.
  const toggleable = !(primary && name === primary);
  const row = el("div", { class: "engineRow", id: `engineRow-${name}`, "data-name": name });
  let toggle = null;
  if (toggleable) {
    toggle = el("button", {
      class: "engineToggle",
      id: `engineToggle-${name}`,
      type: "button",
      role: "switch",
      "aria-checked": "false",
      title: "Вкл = движок фильтрует и игровые порты отдельным экземпляром поверх неизменного общего фильтра. Состояние сохраняется в config.toml.",
    }, [el("span", { class: "engineToggle-knob", "aria-hidden": "true" })]);
    toggle.addEventListener("click", () => onEngineInstanceToggle(name));
    row.append(el("span", { class: "engineToggle-label" }, [
      toggle,
      el("span", { class: "engineToggle-text", text: engineToggleText(name) }),
    ]));
  } else {
    row.append(el("span", { class: "engineRow-name", text: instanceLabel(name, primary) || name }));
  }
  const stateEl = el("span", { class: "engineState", id: `engineState-${name}`, "data-state": "stopped", text: "остановлен" });
  const errorEl = el("span", { class: "engineError hidden", id: `engineError-${name}` });
  row.append(stateEl, errorEl);
  engineRowRefs[name] = { row, toggle, stateEl, errorEl };
  return row;
}

/** Обновить один ряд из enginesState; ряд с запросом в полёте не трогаем. */
function updateEngineRow(name) {
  const refs = engineRowRefs[name];
  if (!refs || enginesState.pending[name]) return; // инвариант: до ответа сервера ряд не перезаписываем
  const inst = enginesState.instances[name] || {};
  const running = !!inst.running;
  const pid = inst.pid;
  const lastError = inst.last_error ? String(inst.last_error) : "";
  if (refs.toggle) {
    refs.toggle.setAttribute("aria-checked", String(!!inst.enabled));
    refs.toggle.disabled = false;
  }
  refs.stateEl.textContent = running ? (pid ? `работает · PID ${pid}` : "работает") : "остановлен";
  refs.stateEl.dataset.state = lastError ? "error" : (running ? "running" : "stopped");
  refs.errorEl.textContent = lastError ? `ошибка: ${lastError}` : "";
  refs.errorEl.classList.toggle("hidden", !lastError);
}

/** Перерисовать карточку: создать/удалить ряды по списку экземпляров, обновить остальные. */
function renderEnginesCard() {
  const rowsBox = $("#orch-engines-rows");
  if (!rowsBox) return;
  const game = engineRowRefs.games;
  if (game) {
    const reason = enginesState.reason;
    $("#engines-retry").classList.toggle("hidden", !enginesState.retry);
    game.row.title = reason || "Изменение запускает или останавливает только игровой экземпляр и сохраняется сразу.";
    if (reason) {
      game.toggle.disabled = true;
      game.toggle.setAttribute("aria-checked", "false");
      game.stateEl.textContent = reason;
      game.stateEl.dataset.state = enginesState.retry ? "error" : "unavailable";
      game.errorEl.textContent = "";
      game.errorEl.classList.add("hidden");
    } else {
      updateEngineRow("games");
    }
  }
  // Соседние тумблеры стабильны: SSE меняет только их значения, не меняет фокус.
  const names = orderedInstanceNames(Object.keys(enginesState.instances), enginesState.primary)
    .filter(name => name !== "games");
  for (const name of Object.keys(engineRowRefs)) {
    if (name !== "games" && !names.includes(name)) {
      engineRowRefs[name].row.remove();
      delete engineRowRefs[name];
    }
  }
  const frag = document.createDocumentFragment();
  for (const name of names) {
    if (!engineRowRefs[name]) frag.append(buildEngineRow(name));
    else frag.append(engineRowRefs[name].row);
    updateEngineRow(name);
  }
  rowsBox.innerHTML = "";
  rowsBox.append(frag);
}

/** Клик по тумблеру: optimistic → подтверждение/откат (модель в шапке секции). */
async function onEngineInstanceToggle(name) {
  const inst = enginesState.instances[name];
  if (enginesState.pending[name] || typeof inst?.enabled !== "boolean" ||
      name === enginesState.primary || (name === "games" && enginesState.reason)) return;
  enginesRevision++;
  const next = !inst.enabled;
  enginesState.pending[name] = true;
  // Optimistic: тумблер сразу в новое положение и заблокирован на время запроса.
  const refs = engineRowRefs[name];
  if (refs && refs.toggle) {
    refs.toggle.setAttribute("aria-checked", String(next));
    refs.toggle.disabled = true;
  }
  const title = engineToggleText(name);
  try {
    const payload = await engineInstanceSetEnabled(name, next, true); // persist=true → config.toml
    // Источник истины — ответ сервера: применяем engine как есть.
    const engine = (payload?.data ?? payload)?.engine;
    if (engine?.enabled !== next || typeof engine.running !== "boolean") {
      throw new Error("Состояние экземпляра не подтверждено");
    }
    if (!enginesState.instances[name]) return;
    enginesState.instances[name] = { ...inst, ...engine, name };
    toast(`Экземпляр «${title}» ${next ? "включён" : "выключен"} — сохранено в config.toml`, "success", 3500);
  } catch (err) {
    toastError(err);
    // Сохранение и запуск на сервере могут завершиться по-разному.
    // После ошибки проверим результат, не повторяя мутацию.
    if (name === "games") unavailableEngines("Проверка статуса…");
    reloadEngines();
  } finally {
    delete enginesState.pending[name];
    renderEnginesCard(); // подтвердить по ответу сервера или откатить на предыдущее состояние
    syncPassFirst(); // POST мог изменить состав работающих движков даже при потере SSE.
  }
}

/** Поздний GET не может затереть более свежий SSE-статус или изменение. */
async function reloadEngines() {
  const revision = ++enginesRevision;
  const retry = $("#engines-retry");
  if (retry) retry.disabled = true;
  try {
    const payload = await getEngines();
    if (revision === enginesRevision) applyEnginesPayload(payload?.data ?? payload);
  } catch (err) {
    if (revision !== enginesRevision) return;
    if (isEnginesDisabledError(err)) unavailableEngines("Один общий движок");
    else unavailableEngines("Статус движков недоступен", true);
  } finally {
    if (retry) retry.disabled = false;
  }
}

function initControlSwitches() {
  const gameToggle = $("#engineToggle-games");
  if (gameToggle) {
    engineRowRefs.games = {
      row: $("#engineRow-games"), toggle: gameToggle,
      stateEl: $("#engineState-games"), errorEl: $("#engineError-games"),
    };
    gameToggle.addEventListener("click", () => onEngineInstanceToggle("games"));
    $("#engines-retry").addEventListener("click", reloadEngines);
  }
  const passToggle = $("#set-pass-first");
  if (passToggle) {
    passToggle.closest("label").title = $("#pass-first-hint").textContent;
    passToggle.addEventListener("click", () => {
      syncPassFirst(passToggle.getAttribute("aria-checked") !== "true");
    });
    $("#pass-first-retry").addEventListener("click", () => syncPassFirst());
    syncPassFirst();
  }
  reloadEngines();
  let lastRun;
  subscribe("status", (status) => {
    if (typeof status?.running !== "boolean") return;
    const run = status.running ? String(status.pid ?? "running") : "stopped";
    if (lastRun !== undefined && lastRun !== run) syncPassFirst();
    lastRun = run;
  });
  subscribe("reconnect", () => {
    reloadEngines();
    syncPassFirst();
  });
}

/* ---------------- Команды ---------------- */

async function toggleEngine() {
  const buttons = ["#btn-engine-toggle"]
    .map((s) => $(s)).filter(Boolean);
  for (const b of buttons) b.disabled = true;
  try {
    // Свежий статус перед ветвлением: SSE мог умереть (прокси/разрыв) и
    // последний известный running устарел — иначе клик шлёт stop вместо start.
    // Ошибка сети — работаем от последнего известного, как раньше.
    try {
      const s = await getStatus();
      state.status = s.data || s;
    } catch { /* API недоступен — решаем по последнему известному статусу */ }
    if (state.status && state.status.running) {
      await engineStop();
      toast("Оркестратор остановлен", "info", 3500);
    } else {
      await engineStart();
      toast("Оркестратор запущен", "success", 3500);
    }
  } catch (err) {
    toastError(err);
  } finally {
    // Разблокировка всегда: раньше при мёртвом SSE кнопка залипала disabled
    // навсегда (applyEngineStatus по SSE-событию не приходил).
    for (const b of buttons) b.disabled = false;
  }
}

async function relearn() {
  const btn = $("#btn-relearn");
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    const order = await confirmReset();
    if (order === null) return;
    const result = await resetLearned(order);
    let message = "Обучение сброшено";
    if (order === "recalculate") {
      message += result.order_recalculated
        ? ". Порядок стратегий пересчитан"
        : ". Недостаточно данных, порядок стратегий сохранён";
    }
    toast(message, "success", 3500);
    appendLine(`[INFO] ${message} (по команде из UI)`);
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
  }
}

/* ---------------- Прямая проверка (POST /api/probes/check) ---------------- */

/** Хосты, для которых сейчас идёт direct-проверка (антидубль кликов) */
const checkingHosts = new Set();

/**
 * Клик по «⚡» на FAIL-строке: проверяем цель напрямую (mode=baseline).
 * ok → тост «direct работает — цель переведена на прямой проход»;
 * fail → тост «direct не работает: detail». Затем обновляем лог/статус,
 * direct-список и счётчик direct-ok в заголовке карточки «Direct».
 *
 * @param {string} host
 * @param {HTMLButtonElement|null} btn
 */
export async function directCheckHost(host, btn = null) {
  host = String(host || "").trim();
  if (!host || checkingHosts.has(host)) return;
  checkingHosts.add(host);
  if (btn) { btn.disabled = true; btn.classList.add("busy"); }
  try {
    const payload = await probesCheck(host, "baseline");
    const result = probeResultOf(payload);
    const ok = !!(result && result.ok);
    const detail = result && result.detail ? String(result.detail) : "";
    const rtt = result && result.rtt_ms !== null && result.rtt_ms !== undefined ? `, rtt ${result.rtt_ms} мс` : "";
    if (ok) {
      toast(`direct работает — цель переведена на прямой проход (${host})`, "success", 6000);
    } else {
      toast(`direct не работает (${host})${detail ? `: ${detail}` : ""}`, "error", 7000);
    }
    appendLine(`[INFO] ⚡ direct-проверка ${host} (baseline): ${ok ? "OK" : "FAIL"}${rtt}${detail ? ` — ${detail}` : ""}`);
    directUpsert(host, ok);
  } catch (err) {
    // ручки /api/probes/check ещё нет или API ошибка — тост, строка списка получает «✗ fail»
    directUpsert(host, false);
    toastError(err);
  } finally {
    checkingHosts.delete(host);
    if (btn) { btn.disabled = false; btn.classList.remove("busy"); }
    applyEngineStatus();
    applyPhase();
    reloadDirectCard();
  }
}

/* ---------------- Direct-список (карточка «Direct») ---------------- */

/** Максимум строк списка: более старые по обновлению вытесняются */
const DIRECT_LIST_MAX = 50;

/** Записи списка: host -> {ok, ts}; порядок Map = от старого обновления к свежему */
const directList = new Map();

const pad2 = (x) => String(x).padStart(2, "0");

/** epoch (мс) → HH:MM:SS локального времени */
function fmtDirectTs(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "—";
  const d = new Date(n);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

/**
 * Обновить/добавить хост в direct-списке: конец Map = самый свежий.
 * Список живёт за сессию — API direct-истории хостами не отдаёт, начальное
 * состояние пустое (наполняется SSE direct_ok и ручными ⚡).
 * @param {string} host
 * @param {boolean} ok
 * @param {number} [ts] epoch-мс момента проверки (по умолчанию сейчас)
 */
export function directUpsert(host, ok, ts = Date.now()) {
  host = String(host || "").trim();
  if (!host) return;
  directList.delete(host);
  directList.set(host, { ok: !!ok, ts });
  while (directList.size > DIRECT_LIST_MAX) {
    directList.delete(directList.keys().next().value);
  }
  renderDirectList();
}

/** Перерисовать список: домен, время последней проверки, результат, «⚡»-повтор */
function renderDirectList() {
  const box = $("#orch-direct-list");
  if (!box) return;
  const empty = $("#orch-direct-empty");
  if (empty) empty.classList.toggle("hidden", directList.size > 0);
  box.innerHTML = "";
  for (const [host, rec] of directList) {
    box.append(el("div", { class: "direct-row" }, [
      el("span", { class: "direct-host mono-cell", text: host, title: host }),
      el("span", { class: "direct-time mono-cell", text: fmtDirectTs(rec.ts) }),
      el("span", { class: `direct-result ${rec.ok ? "cell-ok" : "cell-fail"}`, text: rec.ok ? "✓ ok" : "✗ fail" }),
      el("button", {
        class: "btn btn-ghost btn-recheck",
        text: "⚡",
        title: `Повторная проверка напрямую: ${host}`,
        "data-host": host,
      }),
    ]));
  }
}

/**
 * Счётчик в заголовке карточки «Direct — N»: direct_ok_count из /api/probes/status
 * (сколько целей сейчас на прямом проходе). Если поля/ручки нет — счётчик пуст.
 */
export async function reloadDirectCard() {
  const span = $("#orch-direct-count");
  if (!span) return;
  try {
    const st = await probesStatus();
    const data = st && st.data !== undefined ? st.data : st;
    const n = data ? data.direct_ok_count : undefined;
    span.textContent = typeof n === "number" && Number.isFinite(n) ? ` — ${n}` : "";
  } catch {
    span.textContent = "";
  }
}

const scheduleDirectCardReload = debounce(() => { reloadDirectCard(); }, 500);

/** Тумблер AND/OR активен только при 2+ активных фильтрах (ревью Mistral) */
function updateModeToggle() {
  const toggle = $("#log-mode-toggle");
  if (!toggle) return;
  const active = logFilters.statuses.size + logFilters.protos.size
    + (logFilters.locked ? 1 : 0) + (domainFilter ? 1 : 0);
  toggle.classList.toggle("enabled", active >= 2);
}

/* ---------------- Инициализация ---------------- */

export function initOrchestrator() {
  const filterInput = $("#orch-filter");
  filterInput.addEventListener("input", debounce(() => {
    domainFilter = filterInput.value.trim().toLowerCase();
    updateModeToggle();
    rerender();
    const view = logView();
    view.scrollTop = view.scrollHeight;
  }, 150));
  $("#orch-filter-clear").addEventListener("click", () => {
    filterInput.value = "";
    domainFilter = "";
    updateModeToggle();
    rerender();
  });

  // Чипы-фильтры: статус (✓/✗), лок, протокол (TLS/HTTP/UDP-др.)
  for (const chip of document.querySelectorAll(".chip-toggle[data-filter]")) {
    chip.addEventListener("click", () => {
      if (chip.dataset.filter === "locked") {
        logFilters.locked = !logFilters.locked;
        chip.classList.toggle("active", logFilters.locked);
      } else {
        const set = chip.dataset.filter === "status" ? logFilters.statuses : logFilters.protos;
        const v = chip.dataset.value;
        const nowActive = !set.has(v);
        if (nowActive) set.add(v); else set.delete(v);
        chip.classList.toggle("active", nowActive);
      }
      updateModeToggle();
      rerender();
      const view = logView();
      view.scrollTop = view.scrollHeight;
    });
  }

  // Тумблер режима совпадения: любой (OR) / все (AND)
  for (const btn of document.querySelectorAll("#log-mode-toggle .seg-btn")) {
    btn.addEventListener("click", () => {
      logFilters.mode = btn.dataset.mode === "all" ? "all" : "any";
      for (const b of document.querySelectorAll("#log-mode-toggle .seg-btn")) {
        b.classList.toggle("active", b === btn);
      }
      rerender();
      const view = logView();
      view.scrollTop = view.scrollHeight;
    });
  }

  $("#btn-engine-toggle").addEventListener("click", toggleEngine);
  $("#btn-relearn").addEventListener("click", relearn);
  $("#btn-clear-log").addEventListener("click", () => {
    fullLines = [];
    rerender();
  });

  // Делегированный клик по «⚡» на FAIL-строках лога (строки перерисовываются через innerHTML)
  logView().addEventListener("click", (e) => {
    const btn = e.target && e.target.closest ? e.target.closest(".btn-direct-check") : null;
    if (btn) directCheckHost(btn.dataset.host, btn);
  });

  // Делегированный клик по «⚡» в direct-списке (строки перерисовываются целиком)
  const directListBox = $("#orch-direct-list");
  if (directListBox) {
    directListBox.addEventListener("click", (e) => {
      const btn = e.target && e.target.closest ? e.target.closest(".btn-recheck") : null;
      if (btn) directCheckHost(btn.dataset.host, btn);
    });
  }

  subscribe("log", ({ line }) => {
    if (line) appendLine(line);
    applyPhase();
  });
  subscribe("status", () => {
    applyEngineStatus();
    applyPhase();
    // Экземпляры движка: ключ `engines` в SSE status — та же подписка, новую не плодим.
    const engines = state.status && state.status.engines;
    if (engines && typeof engines === "object") applyEnginesPayload(engines);
  });
  subscribe("error", (message) => toast(message, "error"));
  // direct-список и счётчик «Direct — N» обновляем по событиям проб
  subscribe("probe_result", scheduleDirectCardReload);
  subscribe("probe_cycle", scheduleDirectCardReload);
  subscribe("direct_ok", ({ target, direct_ok }) => {
    // Вердикт по цели: строка в списке + пересчёт счётчика
    if (target) directUpsert(target, direct_ok);
    scheduleDirectCardReload();
  });

  applyPhase();
  applyEngineStatus();
  rerender();
  reloadDirectCard();
  initControlSwitches();
}
