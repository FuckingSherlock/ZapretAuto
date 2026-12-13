// Страница «Блокировки»: GET /api/blocked, запрет/снятие стратегии (рестарт на бэке).
// Свернуто — строка домена + счётчик + диапазоны; раскрытие — чипы стратегий.
// Раскрытые домены переживают перерендер (фильтр, снятие запрета).

import { $, el, setLoading, debounce } from "../dom.js";
import { getBlocked, addBlocked, removeBlocked } from "../api.js";
import { toast, toastError } from "../toast.js";
import { confirmModal, RESTART_WARNING } from "../modal.js";

/** @type {Set<string>} домены с раскрытой detail-строкой */
const expanded = new Set();

function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

/** [0,1,2,97] → ["0–2", "97"] — компактные числовые диапазоны */
export function compactRanges(nums) {
  const s = [...new Set(nums.map(Number).filter(Number.isFinite))].sort((a, b) => a - b);
  const parts = [];
  for (let i = 0; i < s.length;) {
    let j = i;
    while (j + 1 < s.length && s[j + 1] === s[j] + 1) j++;
    parts.push(i === j ? String(s[i]) : `${s[i]}–${s[j]}`);
    i = j + 1;
  }
  return parts;
}

async function reload() {
  const card = $("#page-blocked").querySelector(".card");
  setLoading(card, true);
  try {
    const payload = await getBlocked($("#blocked-filter").value.trim());
    const data = dataOf(payload) || {};
    const items = data.items || [];
    if (data.counts && typeof data.counts === "object") {
      const total = data.counts.total ?? data.counts.all ?? Object.keys(data.counts).length;
      $("#blocked-counts").textContent = `Доменов с блокировками: ${total} · показано: ${items.length}`;
    } else {
      $("#blocked-counts").textContent = `Доменов с блокировками: ${items.length}`;
    }
    renderItems(items);
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(card, false);
  }
}

function renderItems(items) {
  const body = $("#blocked-body");
  body.innerHTML = "";
  if (!items.length) {
    const tr = el("tr");
    const td = el("td", { colspan: "4", class: "empty-table-note", text: "Нет блокировок" });
    tr.append(td);
    body.append(tr);
    return;
  }
  for (const it of items) {
    const strategies = (it.strategies || []).map(Number).filter(Number.isFinite);
    const ranges = compactRanges(strategies).join(", ");
    const open = expanded.has(it.domain) && strategies.length > 0;

    const toggleBtn = strategies.length
      ? el("button", {
          class: "row-toggle-btn",
          title: "Показать / скрыть стратегии",
          "aria-expanded": String(open),
          "aria-label": "Показать/скрыть детали",
          text: "▸",
        })
      : null;
    const main = el("tr", { class: `row-main${open ? " open" : ""}` }, [
      el("td", {}, [toggleBtn ?? el("span", { class: "cell-muted", text: "—" })]),
      el("td", { class: "mono-cell" }, [
        el("span", { text: it.domain }),
        el("span", { class: "count-badge", text: String(strategies.length), title: ranges }),
      ]),
      el("td", { class: "mono-cell muted-cell", text: ranges, title: ranges }),
      el("td", {}, [el("span", {
        class: `tag ${it.user_done ? "user" : "auto"}`,
        text: it.user_done ? "user" : "auto",
      })]),
    ]);

    const detail = el("tr", { class: `row-detail${open ? "" : " hidden"}` });
    const box = el("div", { class: "detail-box" });
    if (!strategies.length) {
      box.append(el("span", { class: "cell-muted", text: "Нет запрещённых стратегий" }));
    }
    for (const s of strategies) {
      box.append(el("span", { class: "chip", title: `Стратегия ${s}` }, [
        el("span", { text: String(s) }),
        el("span", { class: "chip-x", title: `Снять запрет стратегии ${s}`, text: "✕", onclick: () => unblock(it.domain, s) }),
      ]));
    }
    detail.append(el("td", { colspan: "4" }, [box]));

    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        const nowHidden = detail.classList.toggle("hidden");
        main.classList.toggle("open", !nowHidden);
        toggleBtn.setAttribute("aria-expanded", String(!nowHidden));
        if (nowHidden) expanded.delete(it.domain); else expanded.add(it.domain);
      });
    }

    body.append(main, detail);
  }
}

async function unblock(domain, strategy) {
  const ok = await confirmModal(
    `${RESTART_WARNING}\n\nСнять запрет стратегии ${strategy} для ${domain}?`,
    { title: "Снять запрет стратегии?", okLabel: "Разрешить" },
  );
  if (!ok) return;
  try {
    await removeBlocked(domain, strategy);
    toast(`Стратегия ${strategy} разрешена для ${domain}`, "success", 3500);
    reload();
  } catch (err) {
    toastError(err);
  }
}

async function blockManual() {
  const domain = $("#blocked-new-domain").value.trim();
  const strategy = parseInt($("#blocked-new-strategy").value, 10);
  if (!domain) { toast("Укажите домен", "error", 3000); return; }
  if (!Number.isFinite(strategy) || strategy < 0) { toast("Укажите номер стратегии (неотрицательный)", "error", 3000); return; }

  const ok = await confirmModal(
    `${RESTART_WARNING}\n\nЗапретить стратегию ${strategy} для ${domain}?`,
    { title: "Запретить стратегию?", okLabel: "⛔ Запретить" },
  );
  if (!ok) return;
  try {
    await addBlocked(domain, strategy);
    toast(`Стратегия ${strategy} запрещена для ${domain}`, "success", 3500);
    $("#blocked-new-domain").value = "";
    $("#blocked-new-strategy").value = "";
    reload();
  } catch (err) {
    toastError(err);
  }
}

export function reloadBlocked() {
  return reload();
}

export function initBlocked() {
  $("#blocked-filter").addEventListener("input", debounce(reload, 350));
  $("#blocked-reload").addEventListener("click", reload);
  $("#blocked-new-apply").addEventListener("click", blockManual);
}
