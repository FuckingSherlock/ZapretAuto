// Страница «Пробы»: статус проб, таблица результатов (SSE probe_result/probe_cycle),
// сетевой профиль, приоры (топ групп), запаркованные цели.
// Маршруты — docs/probes-and-priors.md §5.

import { $, el, setLoading, debounce } from "../dom.js";

import {
  probesStatus,
  probesResults,
  probesRun,
  probesCheck,
  probeResultOf,
  priorsGet,
  priorsReset,
  priorsDetect,
  parkedList,
  parkedUnpark,
} from "../api.js";

import { subscribe } from "../events.js";

import { toast, toastError } from "../toast.js";

import { confirmModal } from "../modal.js";

/** Beta-параметр априорного распределения (как beta_prior в [priors], дефолт 2.0) */
const BETA_PRIOR = 2.0;

/** Сколько строк результатов запрашиваем */
const RESULTS_LIMIT = 200;

/** Сколько верхних строк приоров показываем */
const PRIORS_TOP = 30;

function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

/* ---------------- Форматирование ---------------- */

const pad2 = (x) => String(x).padStart(2, "0");

/** epoch (сек или мс) → HH:MM:SS; пусто/ноль → "—" */
function fmtTs(ts) {
  let n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "—";
  if (n > 1e12) n = n / 1000; // мс → с
  const d = new Date(n * 1000);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

/** epoch → DD.MM HH:MM:SS */
function fmtTsFull(ts) {
  let n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "—";
  if (n > 1e12) n = n / 1000;
  const d = new Date(n * 1000);
  return `${pad2(d.getDate())}.${pad2(d.getMonth() + 1)} ${fmtTs(ts)}`;
}

/** score 0..1 (или уже проценты) → "83%" */
function fmtScore(score) {
  const s = Number(score);
  if (!Number.isFinite(s)) return "—";
  const pct = s <= 1 ? s * 100 : s;
  return `${Math.round(pct)}%`;
}

/* ---------------- Нормализация ответов (запасные формы) ---------------- */

function extractResults(data) {
  if (Array.isArray(data)) return data;
  if (data && Array.isArray(data.results)) return data.results;
  if (data && Array.isArray(data.items)) return data.items;
  return [];
}

function extractParked(data) {
  if (Array.isArray(data)) return data;
  if (data && Array.isArray(data.items)) return data.items;
  // Бэкенд отдаёт {active: {target: entry}, expired: {target: entry}} — склеиваем обе части.
  if (data && typeof data === "object" && (data.active || data.expired)) {
    const rows = [];
    for (const [part, flag] of [["active", false], ["expired", true]]) {
      const bucket = data[part];
      if (!bucket || typeof bucket !== "object") continue;
      for (const [target, v] of Object.entries(bucket)) {
        rows.push({ target, expired: flag, ...(v && typeof v === "object" ? v : {}) });
      }
    }
    return rows;
  }
  if (data && typeof data === "object") {
    return Object.entries(data).map(([target, v]) => ({
      target,
      ...(v && typeof v === "object" ? v : {}),
    }));
  }
  return [];
}

/**
 * Строки таблицы приоров {group, askey, strat, score}.
 * groups может быть объектом {group: {askey: {strat: [ok, fail]}}} — тогда лучшая
 * стратегия выбирается по posterior (ok+beta)/(ok+fail+2*beta), либо уже массивом топ-строк.
 */
function extractPriorRows(data) {
  const groups = data && data.groups;
  const rows = [];
  if (Array.isArray(groups)) {
    for (const g of groups) {
      rows.push({
        group: g.group ?? g.name ?? "?",
        askey: g.askey ?? "?",
        strat: g.strat ?? g.strategy ?? "—",
        score: g.score,
      });
    }
  } else if (groups && typeof groups === "object") {
    for (const [group, askeys] of Object.entries(groups)) {
      for (const [askey, strats] of Object.entries(askeys || {})) {
        let best = null;
        let bestScore = -1;
        for (const [strat, cnt] of Object.entries(strats || {})) {
          const ok = Number(Array.isArray(cnt) ? cnt[0] : cnt && cnt.ok) || 0;
          const fail = Number(Array.isArray(cnt) ? cnt[1] : cnt && cnt.fail) || 0;
          const score = (ok + BETA_PRIOR) / (ok + fail + 2 * BETA_PRIOR);
          if (score > bestScore) {
            bestScore = score;
            best = strat;
          }
        }
        if (best !== null) rows.push({ group, askey, strat: best, score: bestScore });
      }
    }
  }
  rows.sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0));
  return rows;
}

/* ---------------- Рендер ---------------- */

function renderStatus(st) {
  st = st || {};
  const box = $("#probes-status");
  const enabled = !!st.enabled;
  const running = !!st.running;
  let stateName, ico, text;
  if (!enabled) {
    stateName = "idle";
    ico = "⏸";
    text = "Пробы выключены (probes.enabled = false)";
  } else if (running) {
    stateName = "running";
    ico = "▶";
    text = "Пробы включены и выполняются по расписанию";
  } else {
    stateName = "learning";
    ico = "⏸";
    text = "Пробы включены, но цикл не запущен (сервис остановлен?)";
  }
  box.dataset.state = stateName;
  $("#probes-status-ico").textContent = ico;
  $("#probes-status-text").textContent = text;

  const rawTargets = st.targets_probed !== undefined ? st.targets_probed : st.targets;
  const targets = Array.isArray(rawTargets) ? rawTargets.length : rawTargets;
  const meta = [
    `последний цикл: ${st.last_cycle ? fmtTsFull(st.last_cycle) : "—"}`,
    `целей: ${targets ?? "—"}`,
    `сетевой профиль: ${st.network_profile || "—"}`,
  ];
  // direct_ok_count бэк отдаёт опционально; если поля нет — не показываем
  if (typeof st.direct_ok_count === "number" && Number.isFinite(st.direct_ok_count)) {
    meta.push(`direct-ok: ${st.direct_ok_count}`);
  }
  $("#probes-status-meta").textContent = meta.join(" · ");

  if (st.network_profile) $("#probes-net-profile").textContent = st.network_profile;
}

function renderResults(rows) {
  const body = $("#probes-body");
  body.innerHTML = "";
  $("#probes-empty").classList.toggle("hidden", rows.length > 0);
  $("#probes-results-count").textContent = rows.length ? `${rows.length} строк` : "";
  if (!rows.length) return;
  for (const r of rows) {
    const ok = !!r.ok;
    const target = String(r.target ?? "");
    const mode = String(r.mode || "baseline");
    body.append(
      el("tr", {}, [
        el("td", { class: "mono-cell", text: fmtTs(r.ts) }),
        el("td", { class: "mono-cell", text: target || "?" }),
        el("td", {}, [el("span", {
          class: `tag ${r.mode === "verified" ? "verified" : "baseline"}`,
          text: String(r.mode || "?"),
        })]),
        el("td", {}, [el("span", {
          class: ok ? "cell-ok" : "cell-fail",
          text: ok ? "✓" : "✗",
        })]),
        el("td", { class: "num mono-cell", text: r.rtt_ms !== null && r.rtt_ms !== undefined ? String(r.rtt_ms) : "—" }),
        el("td", { class: "num mono-cell", text: r.strategy !== null && r.strategy !== undefined ? String(r.strategy) : "—" }),
        el("td", { class: "cell-muted", text: String(r.detail ?? "") }),
        el("td", { class: "num" }, [el("button", {
          class: "btn btn-ghost btn-recheck",
          text: "⚡",
          title: `Повторная проверка: ${target} (${mode})`,
          "data-target": target,
          "data-mode": mode,
          onclick: () => recheckRow(target, mode),
        })]),
      ]),
    );
  }
}

function renderPriors(data) {
  data = data || {};
  if (data.network_profile) $("#probes-net-profile").textContent = String(data.network_profile);
  const rows = extractPriorRows(data).slice(0, PRIORS_TOP);
  const body = $("#priors-body");
  body.innerHTML = "";
  $("#priors-empty").classList.toggle("hidden", rows.length > 0);
  $("#priors-count").textContent = rows.length ? `топ ${rows.length}` : "";
  for (const r of rows) {
    body.append(
      el("tr", {}, [
        el("td", { class: "mono-cell", text: String(r.group) }),
        el("td", {}, [el("span", { class: "tag", text: String(r.askey || "").toUpperCase() })]),
        el("td", { class: "num mono-cell", text: String(r.strat) }),
        el("td", { class: "num mono-cell", text: fmtScore(r.score) }),
      ]),
    );
  }
}

function renderParked(items) {
  const body = $("#parked-body");
  body.innerHTML = "";
  $("#parked-empty").classList.toggle("hidden", items.length > 0);
  $("#parked-count").textContent = items.length ? `${items.length} шт.` : "";
  for (const it of items) {
    body.append(
      el("tr", {}, [
        el("td", { class: "mono-cell", text: String(it.target ?? "?") }),
        el("td", {}, [el("span", { class: "tag", text: String(it.askey || "?").toUpperCase() })]),
        el("td", { class: "num mono-cell", text: String(it.fails ?? "—") }),
        el("td", { class: "mono-cell", text: fmtTsFull(it.until) }),
        el("td", {}, [el("button", {
          class: "btn btn-ghost",
          text: "Unpark",
          title: "Развенчать цель досрочно",
          onclick: () => unpark(it.target),
        })]),
      ]),
    );
  }
}

/* ---------------- Загрузка ---------------- */

async function reloadStatus() {
  try {
    renderStatus(dataOf(await probesStatus()));
  } catch (err) {
    toastError(err);
  }
}

async function reloadResults() {
  const page = $("#page-probes");
  setLoading(page, true, "Загрузка результатов…");
  try {
    const mode = $("#probes-mode-filter").value;
    renderResults(extractResults(dataOf(await probesResults(RESULTS_LIMIT, mode))));
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(page, false);
  }
}

async function reloadPriors() {
  try {
    renderPriors(dataOf(await priorsGet()));
  } catch (err) {
    toastError(err);
  }
}

async function reloadParked() {
  try {
    renderParked(extractParked(dataOf(await parkedList())));
  } catch (err) {
    toastError(err);
  }
}

async function reloadAll() {
  await Promise.all([reloadStatus(), reloadResults(), reloadPriors(), reloadParked()]);
}

/* ---------------- Действия ---------------- */

async function runCycle() {
  const btn = $("#probes-run");
  btn.disabled = true;
  btn.textContent = "⏳ Цикл…";
  try {
    const d = dataOf(await probesRun());
    const ran = d && d.n !== undefined ? `, целей: ${d.n}` : "";
    toast(`Цикл проб выполнен${ran}`, "success", 4000);
    await reloadAll();
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
    btn.textContent = "▶ Запустить цикл";
  }
}

async function detectNetwork() {
  const btn = $("#probes-detect-net");
  btn.disabled = true;
  try {
    const d = dataOf(await priorsDetect());
    const profile = d && (d.network_profile || d.profile);
    if (profile) $("#probes-net-profile").textContent = String(profile);
    toast(`Сетевой профиль: ${profile || "определён"}`, "success", 4000);
    await Promise.all([reloadStatus(), reloadPriors()]);
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
  }
}

async function resetPriors() {
  const ok = await confirmModal(
    "Все накопленные приоры (группы, score стратегий, сетевой профиль) будут удалены. " +
    "Порядок перебора стратегий вернётся к исходному.",
    { title: "Сбросить приоры?", okLabel: "🗑 Сбросить" },
  );
  if (!ok) return;
  try {
    await priorsReset();
    toast("Приоры сброшены", "success", 3500);
    await Promise.all([reloadStatus(), reloadPriors()]);
  } catch (err) {
    toastError(err);
  }
}

async function unpark(target) {
  try {
    await parkedUnpark(target);
    toast(`${target} развенчан`, "success", 3500);
    await reloadParked();
  } catch (err) {
    toastError(err);
  }
}

/* ---------------- Ручная проверка (POST /api/probes/check) ---------------- */

/**
 * Тост по результату ручной/повторной проверки.
 * @param {string} target
 * @param {"baseline"|"verified"} mode
 * @param {{ok?: boolean, rtt_ms?: number|null, detail?: string}|null} result
 */
export function toastProbeResult(target, mode, result) {
  const ok = !!(result && result.ok);
  const rtt = result && result.rtt_ms !== null && result.rtt_ms !== undefined ? `, rtt ${result.rtt_ms} мс` : "";
  const detail = result && result.detail ? ` — ${result.detail}` : "";
  if (ok) toast(`⚡ ${target} (${mode}): OK${rtt}`, "success", 5000);
  else toast(`⚡ ${target} (${mode}): FAIL${detail}`, "error", 7000);
}

/**
 * Общая ручная проверка цели: probesCheck → тост → reload результатов и статуса.
 * @param {string} target
 * @param {"baseline"|"verified"} mode
 */
export async function checkTarget(target, mode) {
  target = String(target || "").trim();
  if (!target) {
    toast("Укажите цель для проверки", "error");
    return;
  }
  mode = mode === "verified" ? "verified" : "baseline";
  try {
    const payload = await probesCheck(target, mode);
    toastProbeResult(target, mode, probeResultOf(payload));
    await Promise.all([reloadResults(), reloadStatus()]);
  } catch (err) {
    // ручки ещё нет / API ошибка — тост, UI не падает
    toastError(err);
  }
}

/** Кнопка «Проверить» формы ручной проверки (поля #probe-check-target/#probe-check-mode) */
export async function manualCheck() {
  const input = $("#probe-check-target");
  const modeSel = $("#probe-check-mode");
  const btn = $("#probe-check-run");
  const target = input ? input.value : "";
  const mode = modeSel ? modeSel.value : "baseline";
  if (btn) btn.disabled = true;
  try {
    await checkTarget(target, mode);
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** Повторная проверка строки таблицы результатов (колонка «?») */
export function recheckRow(target, mode) {
  return checkTarget(target, mode);
}

/* ---------------- SSE: живое обновление ---------------- */

const scheduleResultsReload = debounce(() => { reloadResults(); }, 500);
const schedulePriorsReload = debounce(() => { reloadPriors(); }, 800);

/* ---------------- Инициализация ---------------- */

export function reloadProbes() {
  return reloadAll();
}

export function initProbes() {
  $("#probes-reload").addEventListener("click", reloadAll);
  $("#probes-run").addEventListener("click", runCycle);
  $("#probes-mode-filter").addEventListener("change", reloadResults);
  $("#probes-detect-net").addEventListener("click", detectNetwork);
  $("#priors-reset").addEventListener("click", resetPriors);

  // Ручная проверка цели (форма в карточке «Результаты проб»)
  $("#probe-check-run").addEventListener("click", manualCheck);
  $("#probe-check-target").addEventListener("keydown", (e) => {
    if (e.key === "Enter") manualCheck();
  });

  // SSE: новая проба — перезапрос результатов; цикл завершён — статус + результаты + приоры
  subscribe("probe_result", () => scheduleResultsReload());
  subscribe("probe_cycle", () => {
    reloadStatus();
    scheduleResultsReload();
    schedulePriorsReload();
  });
  subscribe("direct_ok", () => reloadStatus());
}
