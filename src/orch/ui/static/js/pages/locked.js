// Страница «Локи»: GET /api/locked, user-lock/unlock (рестарт движка на бэке).

import { $, el, setLoading, debounce } from "../dom.js";
import { api, getLocked, addLocked, removeLocked, getStatus, getRatings } from "../api.js";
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
let reloadTicket = 0;
let busy = false;
let loading = false;
let total = null;

const scheduleLockedReload = debounce(() => {
  if (isModalOpen()) { pendingLockedReload = true; return; }
  pendingLockedReload = false;
  reloadLocked();
}, 300);

function onLockUnlock() {
  if (busy) { pendingLockedReload = true; return; }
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

function updateControls() {
  const all = $("#locked-unlock-all");
  all.textContent = total === null ? "Разлочить все" : `Разлочить все (${total})`;
  all.disabled = busy || loading || !total;
  $("#locked-new-apply").disabled = busy || loading;
  for (const button of $("#locked-body").querySelectorAll("button")) {
    button.disabled = busy || loading || total === null;
  }
}

function setBusy(value) {
  busy = value;
  updateControls();
}

async function reload() {
  if (busy) { pendingLockedReload = true; return; }
  const ticket = ++reloadTicket;
  const card = $("#page-locked").querySelector(".card");
  loading = true;
  updateControls();
  setLoading(card, true);
  try {
    const payload = await getLocked($("#locked-filter").value.trim(), $("#locked-askey").value);
    if (ticket !== reloadTicket) return;
    const data = dataOf(payload) || {};
    if (!Array.isArray(data.items) || !Number.isSafeInteger(data.counts?.total) ||
        data.counts.total < data.items.length) throw new Error("Не удалось проверить число локов");
    if (Array.isArray(data.askeys) && data.askeys.length) {
      askeys = data.askeys;
      fillAskeySelect($("#locked-askey"), true);
      fillAskeySelect($("#locked-new-askey"), false);
    }
    total = data.counts.total;
    $("#locked-counts").textContent = `Показано: ${data.items.length} из ${total}`;
    renderItems(data.items);
  } catch (err) {
    if (ticket !== reloadTicket) return;
    total = null;
    $("#locked-counts").textContent = "Список не подтверждён. Нажмите ↻ для повторной проверки.";
    toastError(err);
  } finally {
    if (ticket === reloadTicket) {
      loading = false;
      updateControls();
      setLoading(card, false);
    }
  }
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

// Только полный срез. Строки таблицы отфильтрованы, а лок определяется парой
// (домен, протокол). Смена стратегии или типа тоже требует нового подтверждения.
async function snapshot() {
  const data = dataOf(await getLocked());
  const invalid = new Error("Не удалось проверить полный список локов. Обновите страницу «Локи».");
  if (!Array.isArray(data?.items) || data.counts?.total !== data.items.length) throw invalid;
  const seen = new Set();
  const items = data.items.map(({ domain, askey, strategy, user_locked }) => {
    if (typeof domain !== "string" || !domain.trim() || typeof askey !== "string" || !askey.trim() ||
        !Number.isSafeInteger(strategy) || typeof user_locked !== "boolean") throw invalid;
    const key = JSON.stringify([domain.trim().toLowerCase(), askey.trim().toLowerCase()]);
    if (seen.has(key)) throw invalid;
    seen.add(key);
    return { domain, askey, strategy, user_locked };
  });
  return { items, bulk: data.capabilities?.unlock_all === true };
}

async function checkStopped() {
  const status = dataOf(await getStatus());
  const stopped = entry => entry?.running === false && entry.pid === null;
  const engines = status?.engines;
  if (!stopped(status) || status.phase !== "stopped" ||
      (engines !== undefined && (engines?.enabled !== true ||
       !Object.hasOwn(engines.instances ?? {}, engines.primary) ||
       !Object.values(engines.instances).every(stopped)))) {
    throw new Error("Для снятия всех локов сначала остановите движок в «Оркестраторе».");
  }
}

async function removeSnapshot({ items, bulk }) {
  if (bulk) {
    await checkStopped();
    const result = dataOf(await api("/api/locked/unlock-all", { method: "POST", body: { items } }));
    if (result?.ok !== true || result.count !== items.length || result.restarted !== false) {
      throw new Error("Не удалось подтвердить пакетное снятие локов.");
    }
    return;
  }
  // В старой 0.1.3 GET /locked вызывает load_history. При переполненной
  // истории снятие защиты локов открыло бы их для штатного вытеснения.
  const history = dataOf(await getRatings(1));
  if (!Number.isSafeInteger(history?.total) || history.total < 0 || history.total > 3000) {
    throw new Error("Не удалось гарантировать сохранность рейтингов. Локи не сняты.");
  }
  // В 0.1.3 один DELETE при работающем движке вызывает его перезапуск.
  // Не запускаем цепочку рестартов. Не повторяем запросы при неопределённом исходе.
  for (const [index, item] of items.entries()) {
    $("#locked-unlock-all").textContent = `Снимаю локи: ${index + 1} из ${items.length}`;
    await checkStopped();
    const result = dataOf(await removeLocked(item.domain, item.askey));
    if (result?.ok !== true || result.restarted !== false) {
      throw new Error("Снятие локов прервано: ответ движка не подтверждён.");
    }
  }
}

async function unlockAll() {
  if (busy || loading || !total || isModalOpen()) return;
  setBusy(true);
  let refresh = false;
  try {
    await checkStopped();
    refresh = true;
    const before = await snapshot();
    const count = before.items.length;
    if (!count) { toast("Локов уже нет", "info"); return; }
    if (isModalOpen() || $("#page-locked").classList.contains("hidden")) return;
    const manual = before.items.filter(item => item.user_locked).length;
    const ok = await confirmModal(
      `Всего: ${count}. Ручных: ${manual}, автоматических: ${count - manual}. ` +
      "Снимутся и локи, скрытые фильтром. Обучение, рейтинги и настройки сохранятся. " +
      "При следующем запуске могут появиться новые автолоки.",
      { title: "Разлочить все?", okLabel: `Разлочить все (${count})` },
    );
    if (!ok) return;
    refresh = false;
    await checkStopped();
    refresh = true;
    const current = await snapshot();
    if (JSON.stringify(current) !== JSON.stringify(before)) {
      throw new Error("Список локов изменился. Проверьте его и подтвердите заново.");
    }
    let failure;
    try { await removeSnapshot(current); }
    catch (err) { failure = err; }

    // Даже changed:true у старого backend не гарантирует удаление из хранилища.
    // Проверяем результат и после ошибки, т.к. часть списка могла быть снята.
    let after;
    try { after = await snapshot(); }
    catch { throw new Error("Не удалось проверить результат. Обновите список локов перед повтором."); }
    const remaining = after.items.length;
    if (remaining || failure) {
      const reason = failure?.message || "Сняты не все локи.";
      toast(`${reason} Осталось: ${remaining}.`, "error", 7000);
    } else {
      toast(`Все локи сняты: ${count}. Обучение сохранено.`, "success", 4500);
    }
  } catch (err) {
    toastError(err);
  } finally {
    setBusy(false);
    if (refresh || pendingLockedReload) {
      pendingLockedReload = false;
      reload(); // перечитать текущую выборку, не меняя фильтры
    }
  }
}

async function unlock(item) {
  if (busy || isModalOpen()) return;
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
  setBusy(true);
  try {
    await removeLocked(item.domain, item.askey);
    toast(`${item.domain} разлочен — начнётся переобучение`, "success", 3500);
  } catch (err) {
    toastError(err);
  } finally {
    setBusy(false);
    pendingLockedReload = false;
    reload();
  }
}

async function lockManual() {
  if (busy || isModalOpen()) return;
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
  setBusy(true);
  try {
    await addLocked(domain, askey, strategy);
    toast(`${domain} залочен на стратегии ${strategy}`, "success", 3500);
    $("#locked-new-domain").value = "";
    $("#locked-new-strategy").value = "";
  } catch (err) {
    toastError(err);
  } finally {
    setBusy(false);
    pendingLockedReload = false;
    reload();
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
  $("#locked-reload").after(el("button", {
    id: "locked-unlock-all", class: "btn btn-danger-ghost", type: "button",
    title: "Снять все локи, в том числе скрытые фильтром. Для этого остановите движок.",
    onclick: unlockAll,
  }));
  updateControls();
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
