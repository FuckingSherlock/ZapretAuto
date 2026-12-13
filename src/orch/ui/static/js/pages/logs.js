// Страница «Логи» (история): GET /api/logs, просмотр хвоста, удаление, очистка всех.

import { $, el, setLoading, fmtBytes } from "../dom.js";
import { getLogs, getLogTail, deleteLog, clearLogs } from "../api.js";
import { toast, toastError } from "../toast.js";
import { confirmModal } from "../modal.js";

function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

async function reload() {
  const page = $("#page-logs");
  setLoading(page, true);
  try {
    const logs = dataOf(await getLogs()) || [];
    const list = $("#logs-list");
    list.innerHTML = "";
    const safeLogs = Array.isArray(logs) ? logs : [];
    $("#logs-empty").classList.toggle("hidden", safeLogs.length > 0);
    for (const item of safeLogs) {
      list.append(
        el("div", { class: "card log-item" }, [
          el("span", { class: "log-id", text: item.log_id }),
          el("span", {
            class: "log-meta",
            text: `${fmtBytes(item.size)}${item.created ? ` · ${item.created}` : ""}`,
          }),
          el("button", { class: "btn", text: "👀 Просмотреть", onclick: () => viewTail(item.log_id) }),
          el("button", { class: "btn btn-danger-ghost", text: "🗑 Удалить", onclick: () => remove(item.log_id) }),
        ]),
      );
    }
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(page, false);
  }
}

async function viewTail(logId) {
  const overlay = $("#logview-overlay");
  const tailBox = $("#logview-tail");
  $("#logview-title").textContent = `Лог ${logId}`;
  tailBox.textContent = "Загрузка…";
  overlay.classList.remove("hidden");
  try {
    const data = dataOf(await getLogTail(logId)) || {};
    tailBox.textContent = String(data.tail || "(пусто)");
  } catch (err) {
    tailBox.textContent = "";
    toastError(err);
  }
}

function closeView() {
  $("#logview-overlay").classList.add("hidden");
  $("#logview-tail").textContent = "";
}

async function remove(logId) {
  const ok = await confirmModal(
    `Лог ${logId} будет удалён безвозвратно.`,
    { title: "Удалить лог?", okLabel: "🗑 Удалить" },
  );
  if (!ok) return;
  try {
    await deleteLog(logId);
    toast(`Лог ${logId} удалён`, "success", 3500);
    reload();
  } catch (err) {
    toastError(err);
  }
}

async function removeAll() {
  const ok = await confirmModal(
    "Все сохранённые логи оркестратора будут удалены.",
    { title: "Очистить все логи?", okLabel: "🗑 Очистить все" },
  );
  if (!ok) return;
  try {
    await clearLogs();
    toast("Логи удалены", "success", 3500);
    reload();
  } catch (err) {
    toastError(err);
  }
}

export function reloadLogs() {
  return reload();
}

export function initLogs() {
  $("#logs-reload").addEventListener("click", reload);
  $("#logs-clear-all").addEventListener("click", removeAll);
  $("#logview-close").addEventListener("click", closeView);
  $("#logview-close2").addEventListener("click", closeView);
  $("#logview-overlay").addEventListener("click", (e) => {
    if (e.target === $("#logview-overlay")) closeView();
  });
}
