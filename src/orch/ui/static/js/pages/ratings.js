// Страница «Рейтинги»: GET /api/ratings + очистка истории (DELETE /api/history).
// Компактная таблица: строка = домен (лучшая стратегия, успехи/неудачи, %);
// клик по шеврону — детали по стратегиям. Фильтр и сортировка клиентские.

import { $, el, setLoading, debounce } from "../dom.js";
import { getRatings, clearHistory } from "../api.js";
import { toast, toastError } from "../toast.js";
import { confirmModal } from "../modal.js";

/** @type {Set<string>} домены с раскрытой detail-строкой */
const expanded = new Set();

/** @type {Array} полный ответ /api/ratings (без фильтра) */
let allRows = [];

/** Лучшая стратегия считается только по записям с достаточным числом попыток */
const MIN_ATTEMPTS_FOR_BEST = 3;

function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

function entryOk(e) { return Number(e.successes) || 0; }
function entryFail(e) { return Number(e.failures) || 0; }

function totals(row) {
  let ok = 0, fail = 0;
  for (const e of (row.entries || [])) { ok += entryOk(e); fail += entryFail(e); }
  return { ok, fail, total: ok + fail };
}

function activity(row) {
  return totals(row).total;
}

/** rate записи как проценты (0..100); rate может прийти долей или процентами */
function entryRatePct(e) {
  const rate = Number(e.rate);
  const ok = entryOk(e), fail = entryFail(e);
  const total = ok + fail;
  if (Number.isFinite(rate) && total > 0) return rate <= 1 ? (rate * 100) : rate;
  return total > 0 ? (ok / total) * 100 : 0;
}

/** Лучшая стратегия: максимум rate среди записей с попытками >= MIN_ATTEMPTS_FOR_BEST */
function bestEntry(row) {
  let best = null;
  for (const e of (row.entries || [])) {
    const attempts = entryOk(e) + entryFail(e);
    if (attempts < MIN_ATTEMPTS_FOR_BEST) continue;
    const rate = entryRatePct(e);
    if (!best || rate > best.rate) best = { strategy: e.strategy, rate };
  }
  return best;
}

async function reload() {
  const page = $("#page-ratings");
  setLoading(page, true);
  try {
    const data = dataOf(await getRatings(100)) || {};
    allRows = data.rows || [];
    render();
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(page, false);
  }
}

/** Фильтр по подстроке домена + сортировка по активности, рендер таблицы */
function render() {
  const needle = $("#ratings-filter").value.trim().toLowerCase();
  const filtered = needle
    ? allRows.filter((r) => String(r.domain).toLowerCase().includes(needle))
    : allRows;
  const sorted = [...filtered].sort((a, b) => activity(b) - activity(a));

  $("#ratings-counts").textContent = `Доменов в истории: ${allRows.length}` +
    (needle ? ` · по фильтру: ${sorted.length}` : "");
  $("#ratings-empty").classList.toggle("hidden", sorted.length > 0);

  const body = $("#ratings-body");
  body.innerHTML = "";
  for (const r of sorted) {
    const [main, detail] = buildDomainRow(r);
    body.append(main, detail);
  }
}

function buildDomainRow(row) {
  const { ok, fail, total } = totals(row);
  const rate = total > 0 ? Math.round((ok / total) * 100) : 0;
  const best = bestEntry(row);
  const open = expanded.has(row.domain);

  const toggleBtn = el("button", {
    class: "row-toggle-btn",
    title: "Детали по стратегиям",
    "aria-expanded": String(open),
    "aria-label": "Показать/скрыть детали",
    text: "▸",
  });

  const bar = el("span", { class: "mini-bar" });
  if (total > 0) {
    bar.append(el("span", { class: "seg-ok", style: `width:${(ok / total) * 100}%` }));
    if (fail > 0) bar.append(el("span", { class: "seg-fail", style: `width:${(fail / total) * 100}%` }));
  }

  const main = el("tr", { class: `row-main${open ? " open" : ""}` }, [
    el("td", {}, [toggleBtn]),
    el("td", { class: "mono-cell", text: row.domain }),
    el("td", {}, [best
      ? el("span", { class: "tag", text: `№ ${best.strategy}`, title: `rate ${Math.round(best.rate)}% (${MIN_ATTEMPTS_FOR_BEST}+ попыток)` })
      : el("span", { class: "cell-muted", text: "—" })]),
    el("td", { class: "num", text: String(ok) }),
    el("td", { class: "num", text: String(fail) }),
    el("td", {}, [bar, el("span", { class: "rate-num", text: ` ${rate}%` })]),
    el("td", {}, [el("button", {
      class: "btn btn-ghost",
      text: "🗑",
      title: "Очистить историю домена",
      onclick: () => clearDomain(row.domain),
    })]),
  ]);

  const detail = el("tr", { class: `row-detail${open ? "" : " hidden"}` });
  detail.append(el("td", { colspan: "7" }, [buildEntries(row.entries || [])]));

  toggleBtn.addEventListener("click", () => {
    const nowHidden = detail.classList.toggle("hidden");
    main.classList.toggle("open", !nowHidden);
    toggleBtn.setAttribute("aria-expanded", String(!nowHidden));
    if (nowHidden) expanded.delete(row.domain); else expanded.add(row.domain);
  });

  return [main, detail];
}

/** Детали домена: стратегии с попытками, по успешности; без попыток — свёрнутый хвост */
function buildEntries(entries) {
  const box = el("div", { class: "entries" });
  const rows = [];
  let skipped = 0;
  for (const e of (entries || [])) {
    const ok = entryOk(e), fail = entryFail(e);
    if (ok + fail === 0) { skipped++; continue; }
    rows.push({ e, ok, fail });
  }
  rows.sort((a, b) => (b.ok - a.ok) || ((b.ok + b.fail) - (a.ok + a.fail)));
  for (const { e, ok, fail } of rows) {
    const total = ok + fail;
    const bar = el("span", { class: "entry-bar" });
    bar.append(el("span", { class: "seg-ok", style: `width:${(ok / total) * 100}%` }));
    if (fail > 0) bar.append(el("span", { class: "seg-fail", style: `width:${(fail / total) * 100}%` }));
    box.append(
      el("div", { class: `entry-row${ok === 0 ? " zero" : ""}` }, [
        el("span", { class: "mono", text: `№ ${e.strategy}` }),
        bar,
        el("span", { text: `🟢 ${ok} · 🔴 ${fail} · ${Math.round((ok / total) * 100)}%` }),
      ]),
    );
  }
  if (skipped > 0) {
    box.append(el("div", { class: "cell-muted", text: `и ещё ${skipped} стратегий без попыток` }));
  }
  if (!rows.length && !skipped) {
    box.append(el("div", { class: "cell-muted", text: "Нет данных по стратегиям" }));
  }
  return box;
}

async function clearDomain(domain) {
  const ok = await confirmModal(
    `История обучения для ${domain} будет удалена. Оркестратор начнёт перебор стратегий для этого домена заново.`,
    { title: "Очистить историю домена?", okLabel: "🗑 Очистить" },
  );
  if (!ok) return;
  try {
    await clearHistory(domain);
    expanded.delete(domain);
    toast(`История ${domain} очищена`, "success", 3500);
    reload();
  } catch (err) {
    toastError(err);
  }
}

async function clearAll() {
  const ok = await confirmModal(
    "Вся история обучения будет удалена. Рейтинги обнулятся.",
    { title: "Очистить всю историю?", okLabel: "🗑 Очистить всё" },
  );
  if (!ok) return;
  try {
    await clearHistory(null);
    expanded.clear();
    toast("История очищена", "success", 3500);
    reload();
  } catch (err) {
    toastError(err);
  }
}

export function reloadRatings() {
  return reload();
}

export function initRatings() {
  $("#ratings-filter").addEventListener("input", debounce(render, 200));
  $("#ratings-reload").addEventListener("click", reload);
  $("#ratings-clear-all").addEventListener("click", clearAll);
}
