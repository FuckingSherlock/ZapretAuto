// Страница «Локи»: GET /api/locked, user-lock/unlock (рестарт движка на бэке).

import { $, el, esc, setLoading, debounce } from "../dom.js";
import { getLocked, addLocked, removeLocked } from "../api.js";
import { toast, toastError } from "../toast.js";
import { confirmModal, isModalOpen, RESTART_WARNING } from "../modal.js";
import { subscribe } from "../events.js";

const ASKEYS_FALLBACK = ["tls", "http", "quic", "discord", "wireguard", "mtproto", "dns", "stun", "unknown"];

/** @type {string[]} фактические askeys из ответа (пополняется) */
let askeys = [...ASKEYS_FALLBACK];

// Инвариант «список локов актуален»: на lock/unlock — перезагрузка (debounce 300 мс,
// пачка событий даёт одну). Если в момент срабатывания открыта модалка —
// перезагрузку откладываем, событие не теряем: pendingLockedReload довезёт его
// до закрытия модалки (flushPendingLockedReload — после confirmModal на этой
// странице, по возврату фокуса окна, а также по следующему lock/unlock, т.к.
// debounce проверяет модалку в момент срабатывания таймера).
let pendingLockedReload = false;

const scheduleLockedReload = debounce(() => {
  if (isModalOpen()) { pendingLockedReload = true; return; }
  pendingLockedReload = false;
  reloadLocked();
}, 300);

function onLockUnlock() {
  scheduleLockedReload();
}

/** Выполнить отложенную перезагрузку, если модалка уже закрыта. */
function flushPendingLockedReload() {
  if (pendingLockedReload && !isModalOpen()) {
    pendingLockedReload = false;
    reloadLocked();
  }
}

function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

function fillAskeySelect(sel, withAll) {
  const prev = sel.value;
  sel.innerHTML = "";
  if (withAll) sel.append(el("option", { value: "", text: "Все AS" }));
  for (const a of askeys) sel.append(el("option", { value: a, text: a.toUpperCase() }));
  if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
}

async function reload() {
  const card = $("#page-locked").querySelector(".card");
  setLoading(card, true);
  try {
    const payload = await getLocked($("#locked-filter").value.trim(), $("#locked-askey").value);
    const data = dataOf(payload) || {};
    if (Array.isArray(data.askeys) && data.askeys.length) {
      askeys = data.askeys;
      fillAskeySelect($("#locked-askey"), true);
      fillAskeySelect($("#locked-new-askey"), false);
    }
    renderCounts(data.counts, data.items ? data.items.length : 0);
    renderItems(data.items || []);
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(card, false);
  }
}

function renderCounts(counts, shown) {
  const box = $("#locked-counts");
  box.innerHTML = "";
  const total = counts && typeof counts === "object" ? counts.total ?? counts.all ?? null : null;
  box.textContent = `Показано: ${shown}${total !== null ? ` из ${total}` : ""}`;
}

function renderItems(items) {
  const body = $("#locked-body");
  body.innerHTML = "";
  if (!items.length) {
    const tr = el("tr");
    const td = el("td", { colspan: "5", class: "empty-table-note" });
    td.textContent = "Нет залоченных доменов";
    tr.append(td);
    body.append(tr);
    return;
  }
  for (const it of items) {
    const actions = el("td");
    // Автолоки тоже снимаются вручную: бэкенд (remove_locked_strategy →
    // locked_manager.unlock + рестарт движка с re-seed PRELOADED) не делает
    // различий user/auto — ограничение было только в UI.
    const unlockBtn = el("button", {
      class: "btn btn-ghost",
      title: it.user_locked
        ? "Разлочить (движок перезапустится штатно)"
        : "Разлочить автолок: движок перезапустится штатно, обучение цели начнётся заново",
      text: "🔓",
      onclick: () => unlock(it),
    });
    actions.append(unlockBtn);

    // домен, по которому есть и запреты стратегий — помечаем
    const domainCell = el("td", { class: "mono-cell" });
    domainCell.append(document.createTextNode(it.domain));
    if (it.is_blocked) {
      domainCell.append(" ", el("span", { class: "tag", title: "Есть запрещённые стратегии для этого домена", text: "⛔" }));
    }

    body.append(
      el("tr", {}, [
        domainCell,
        el("td", {}, [el("span", { class: "tag", text: String(it.askey || "").toUpperCase() })]),
        el("td", { class: "mono-cell num", text: String(it.strategy) }),
        el("td", {}, [el("span", {
          class: `tag ${it.user_locked ? "user" : "auto"}`,
          text: it.user_locked ? "user" : "auto",
        })]),
        actions,
      ]),
    );
  }
}

async function unlock(item) {
  const kind = item.user_locked
    ? "Пользовательский лок"
    : "Автолок (поставлен оркестратором)";
  const ok = await confirmModal(
    `${RESTART_WARNING}\n\n${kind}: разлочить ${item.domain} [${String(item.askey).toUpperCase()}]? ` +
    "Движок перезапустится штатно, перебор стратегий для цели начнётся заново. " +
    "После переобучения оркестратор может залочить цель снова.",
    { title: "Разлочить домен?", okLabel: "🔓 Разлочить" },
  );
  if (!ok) { flushPendingLockedReload(); return; }
  try {
    await removeLocked(item.domain, item.askey);
    toast(`${item.domain} разлочен — начнётся переобучение`, "success", 3500);
    pendingLockedReload = false; // этот reload() уже освежает список
    reload();
  } catch (err) {
    toastError(err);
  }
}

async function lockManual() {
  const domain = $("#locked-new-domain").value.trim();
  const askey = $("#locked-new-askey").value;
  const strategy = parseInt($("#locked-new-strategy").value, 10);
  if (!domain) { toast("Укажите домен", "error", 3000); return; }
  if (!Number.isFinite(strategy)) { toast("Укажите номер стратегии (целое число)", "error", 3000); return; }

  const ok = await confirmModal(
    `${RESTART_WARNING}\n\nЗалочить ${domain} [${askey.toUpperCase()}] на стратегии ${strategy}?`,
    { title: "Залочить вручную?", okLabel: "🔒 Залочить" },
  );
  if (!ok) { flushPendingLockedReload(); return; }
  try {
    await addLocked(domain, askey, strategy);
    toast(`${domain} залочен на стратегии ${strategy}`, "success", 3500);
    $("#locked-new-domain").value = "";
    $("#locked-new-strategy").value = "";
    pendingLockedReload = false; // этот reload() уже освежает список
    reload();
  } catch (err) {
    toastError(err);
  }
}

export function reloadLocked() {
  return reload();
}

export function initLocked() {
  fillAskeySelect($("#locked-askey"), true);
  fillAskeySelect($("#locked-new-askey"), false);
  $("#locked-filter").addEventListener("input", debounce(reload, 350));
  $("#locked-askey").addEventListener("change", reload);
  $("#locked-reload").addEventListener("click", reload);
  $("#locked-new-apply").addEventListener("click", lockManual);
  // SSE lock/unlock → автообновление таблицы. Фильтры не сбрасываются:
  // reload() читает значения #locked-filter/#locked-askey в момент вызова.
  subscribe("lock", onLockUnlock);
  subscribe("unlock", onLockUnlock);
  // Инвариант реконнекта: после обрыва SSE сервер шлёт только стартовый status,
  // пропущенные lock/unlock не повторяет — перечитываем список целиком, без debounce.
  subscribe("reconnect", () => { pendingLockedReload = false; reloadLocked(); });
  window.addEventListener("focus", flushPendingLockedReload);
}
