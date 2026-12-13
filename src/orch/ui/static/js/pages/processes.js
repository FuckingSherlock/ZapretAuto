// Страница «Процессы»: правила исключения трафика выбранных процессов из движка (process-rules).
// Ручки бэкенда (process-rules-svc): GET/PUT /api/process-rules, POST /api/process-rules/add|remove|toggle|run,
// GET /api/process-rules/status. Автообновление — каждые 5 с, только пока страница активна.

import { $, $$, el, setLoading } from "../dom.js";

import {
  processRulesGet,
  processRulesPut,
  processRulesAdd,
  processRulesRemove,
  processRulesToggle,
  processRulesStatus,
  processRulesRun,
} from "../api.js";

import { toast, toastError } from "../toast.js";

import { confirmModal } from "../modal.js";

/** Интервал автообновления страницы, мс (пока страница не скрыта) */
const REFRESH_MS = 5000;

/** Сколько IP из excluded_ip_list показываем chip'ами */
const MAX_IP_CHIPS = 50;

/** @param {object} payload ответ api() — достаём data, если обёртка {ok, data} */
function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

const pad2 = (x) => String(x).padStart(2, "0");

/** epoch (сек или мс) → DD.MM HH:MM:SS; пусто/ноль → "—" */
function fmtTsFull(ts) {
  let n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "—";
  if (n > 1e12) n = n / 1000; // мс → с
  const d = new Date(n * 1000);
  return `${pad2(d.getDate())}.${pad2(d.getMonth() + 1)} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

/** boolean → «да»/«нет» */
function fmtBool(v) {
  return v ? "да" : "нет";
}

/* ---------------- Рендер ---------------- */

/**
 * Карточка «Статус»: enabled/running/last_tick/excluded_ips/hups_sent/exclude_file.
 * @param {object} st data из GET /api/process-rules/status
 */
function renderStatus(st) {
  st = st || {};
  const box = $("#pr-status");
  const enabled = !!st.enabled;
  const running = !!st.running;
  let stateName, ico, text;
  if (!enabled) {
    stateName = "idle";
    ico = "⏸";
    text = "Исключение процессов выключено (process_rules.enabled = false)";
  } else if (running) {
    stateName = "running";
    ico = "▶";
    text = "Исключение процессов включено, резолвер работает по расписанию";
  } else {
    stateName = "learning";
    ico = "⏸";
    text = "Включено, но резолвер не запущен (сервис остановлен?)";
  }
  box.dataset.state = stateName;
  $("#pr-status-ico").textContent = ico;
  $("#pr-status-text").textContent = text;

  $("#pr-st-enabled").textContent = fmtBool(enabled);
  $("#pr-st-running").textContent = fmtBool(running);
  $("#pr-st-last-tick").textContent = fmtTsFull(st.last_tick);
  $("#pr-st-excluded").textContent = st.excluded_ips !== null && st.excluded_ips !== undefined ? String(st.excluded_ips) : "—";
  $("#pr-st-hups").textContent = st.hups_sent !== null && st.hups_sent !== undefined ? String(st.hups_sent) : "—";
  $("#pr-exclude-file").textContent = st.exclude_file ? String(st.exclude_file) : "—";
}

/**
 * Таблица правил + поля секции (enabled, interval_sec).
 * Строки несут data-name/data-pattern — по ним «Сохранить» собирает rules из DOM.
 * @param {object} cfg data из GET /api/process-rules: {enabled, interval_sec, rules: [{name, pattern, enabled}]}
 */
function renderRules(cfg) {
  cfg = cfg || {};
  const rules = Array.isArray(cfg.rules) ? cfg.rules : [];

  const enabledCb = $("#pr-enabled");
  if (document.activeElement !== enabledCb) enabledCb.checked = !!cfg.enabled;
  const intervalInput = $("#pr-interval");
  if (document.activeElement !== intervalInput && cfg.interval_sec !== undefined && cfg.interval_sec !== null) {
    intervalInput.value = String(cfg.interval_sec);
  }

  const body = $("#pr-rules-body");
  body.innerHTML = "";
  $("#pr-rules-empty").classList.toggle("hidden", rules.length > 0);
  $("#pr-rules-count").textContent = rules.length ? `${rules.length} шт.` : "";

  for (const r of rules) {
    const name = String(r.name ?? "");
    const pattern = String(r.pattern ?? "");
    const cb = el("input", {
      type: "checkbox",
      class: "pr-rule-enabled",
      title: "Включить/выключить правило (POST toggle)",
    });
    cb.checked = !!r.enabled;
    cb.addEventListener("change", () => onToggle(name, cb.checked));
    body.append(
      el("tr", { "data-name": name, "data-pattern": pattern }, [
        el("td", { class: "mono-cell", text: name }),
        el("td", { class: "mono-cell", text: pattern }),
        el("td", {}, [cb]),
        el("td", {}, [el("button", {
          class: "btn btn-ghost pr-rule-del",
          text: "✕",
          title: `Удалить правило «${name}»`,
          onclick: () => onRemove(name),
        })]),
      ]),
    );
  }
}

/**
 * Таблица matched: правило → список PID'ов.
 * @param {Record<string, number[]>} matched из status.matched
 */
function renderMatched(matched) {
  const body = $("#pr-matched-body");
  body.innerHTML = "";
  const entries = matched && typeof matched === "object" ? Object.entries(matched) : [];
  $("#pr-matched-empty").classList.toggle("hidden", entries.length > 0);
  for (const [rule, pids] of entries) {
    const list = Array.isArray(pids) ? pids : [];
    body.append(
      el("tr", {}, [
        el("td", {}, [el("span", { class: "tag user", text: String(rule) })]),
        el("td", { class: "mono-cell", text: list.length ? list.map(String).join(", ") : "—" }),
      ]),
    );
  }
}

/**
 * Chip'ы исключённых IP (не более MAX_IP_CHIPS) + mtime файла.
 * @param {object} st data из GET /api/process-rules/status
 */
function renderIps(st) {
  st = st || {};
  const list = Array.isArray(st.excluded_ip_list) ? st.excluded_ip_list : [];
  const total = st.excluded_ips !== null && st.excluded_ips !== undefined ? Number(st.excluded_ips) : list.length;

  const ul = $("#pr-ip-list");
  ul.innerHTML = "";
  $("#pr-ip-empty").classList.toggle("hidden", list.length > 0);
  $("#pr-ip-count").textContent = Number.isFinite(total) && total > 0 ? `всего: ${total}` : "";

  for (const ip of list.slice(0, MAX_IP_CHIPS)) {
    ul.append(el("li", { class: "chip", text: String(ip) }));
  }
  if (list.length > MAX_IP_CHIPS) {
    ul.append(el("li", { class: "chip default", text: `+ ещё ${list.length - MAX_IP_CHIPS}` }));
  }
  $("#pr-ip-mtime").textContent = fmtTsFull(st.exclude_file_mtime);
}

/* ---------------- Загрузка ---------------- */

async function loadAll() {
  const page = $("#page-processes");
  setLoading(page, true, "Загрузка…");
  try {
    const [cfgRaw, stRaw] = await Promise.all([processRulesGet(), processRulesStatus()]);
    const cfg = dataOf(cfgRaw) || {};
    const st = dataOf(stRaw) || {};
    renderRules(cfg);
    renderStatus({ ...st, enabled: st.enabled !== undefined ? st.enabled : cfg.enabled });
    renderMatched(st.matched);
    renderIps(st);
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(page, false);
  }
}

/** Собрать rules из DOM таблицы (имя/pattern из data-*, enabled из чекбокса строки) */
function collectRulesFromDom() {
  /** @type {Array<{name: string, pattern: string, enabled: boolean}>} */
  const rules = [];
  for (const row of $$("#pr-rules-body tr")) {
    const name = row.getAttribute("data-name");
    const pattern = row.getAttribute("data-pattern");
    if (!name || !pattern) continue;
    const cb = row.querySelector(".pr-rule-enabled");
    rules.push({ name, pattern, enabled: !!(cb && cb.checked) });
  }
  return rules;
}

/* ---------------- Действия ---------------- */

/** Тоггл правила чекбоксом → POST toggle, затем перезагрузка (при ошибке — чтобы вернуть чекбокс) */
async function onToggle(name, enabled) {
  try {
    await processRulesToggle(name, enabled);
    toast(`Правило «${name}»: ${enabled ? "включено" : "выключено"}`, "success", 3000);
  } catch (err) {
    toastError(err);
  } finally {
    await loadAll();
  }
}

/** Удаление правила ✕ → подтверждение → POST remove */
async function onRemove(name) {
  const ok = await confirmModal(
    `Удалить правило «${name}» из process-rules?`,
    { title: "Удалить правило?", okLabel: "🗑 Удалить" },
  );
  if (!ok) return;
  try {
    await processRulesRemove(name);
    toast(`Правило «${name}» удалено`, "success", 3000);
    await loadAll();
  } catch (err) {
    toastError(err);
  }
}

/** Добавление правила из формы → POST add (regex не валидируем на клиенте: паттерны в стиле Python/PCRE, напр. «(?i)…», JS RegExp их не примет — валидирует бэкенд) */
async function onAdd() {
  const nameEl = $("#pr-new-name");
  const patternEl = $("#pr-new-pattern");
  const name = nameEl.value.trim();
  const pattern = patternEl.value.trim();
  if (!name) { toast("Укажите имя правила", "error", 3000); return; }
  if (!pattern) { toast("Укажите regex pattern", "error", 3000); return; }
  const enabled = $("#pr-new-enabled").checked;
  try {
    await processRulesAdd(name, pattern, enabled);
    toast(`Правило «${name}» добавлено`, "success", 3000);
    nameEl.value = "";
    patternEl.value = "";
    await loadAll();
  } catch (err) {
    toastError(err);
  }
}

/** «Сохранить» → PUT /api/process-rules со всеми rules, собранными из DOM таблицы */
async function onSave() {
  const interval = Number($("#pr-interval").value);
  /** @type {{enabled: boolean, interval_sec?: number, rules: Array<{name: string, pattern: string, enabled: boolean}>}} */
  const payload = {
    enabled: $("#pr-enabled").checked,
    rules: collectRulesFromDom(),
  };
  if (Number.isFinite(interval) && interval > 0) payload.interval_sec = interval;
  try {
    await processRulesPut(payload);
    toast("Настройки process-rules сохранены", "success", 3500);
    await loadAll();
  } catch (err) {
    toastError(err);
  }
}

/** «▶ Пересчитать» → POST run (ручной цикл резолва + hup), затем перезагрузка статуса */
async function onRun() {
  const btn = $("#pr-run");
  btn.disabled = true;
  btn.textContent = "⏳ Пересчёт…";
  try {
    await processRulesRun();
    toast("Цикл пересчёта выполнен: файл исключений обновлён, движку отправлен hup", "success", 4000);
    await loadAll();
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
    btn.textContent = "▶ Пересчитать";
  }
}

/* ---------------- Инициализация ---------------- */

/** Перезагрузить все данные страницы (вызывается роутером при входе на страницу) */
export function reloadProcesses() {
  return loadAll();
}

export function initProcesses() {
  $("#pr-reload").addEventListener("click", () => loadAll());
  $("#pr-add").addEventListener("click", onAdd);
  $("#pr-new-name").addEventListener("keydown", (e) => { if (e.key === "Enter") onAdd(); });
  $("#pr-new-pattern").addEventListener("keydown", (e) => { if (e.key === "Enter") onAdd(); });
  $("#pr-save").addEventListener("click", onSave);
  $("#pr-run").addEventListener("click", onRun);

  // Автообновление каждые 5 с, только пока страница «Процессы» активна (секция не скрыта).
  setInterval(() => {
    if ($("#page-processes").classList.contains("hidden")) return;
    loadAll();
  }, REFRESH_MS);
}
