// Страница «Whitelist»: GET /api/whitelist, add/remove (hup-reload, рестарт не нужен).
// Пользовательский список — чипы с удалением; базовый — свёрнутый details-блок.

import { $, el, setLoading } from "../dom.js";
import { getWhitelist, addWhitelist, removeWhitelist } from "../api.js";
import { toast, toastError } from "../toast.js";

function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

async function reload() {
  const page = $("#page-whitelist");
  setLoading(page, true);
  try {
    const data = dataOf(await getWhitelist()) || {};
    const user = data.user || [];
    const def = data.default || [];
    renderUser(user);
    renderDefault(def);
    $("#wl-counts").textContent = `пользовательских: ${user.length} · базовых: ${def.length}`;
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(page, false);
  }
}

function renderUser(domains) {
  const list = $("#wl-user-list");
  list.innerHTML = "";
  $("#wl-user-empty").classList.toggle("hidden", domains.length > 0);
  for (const d of domains) {
    list.append(
      el("li", { class: "chip" }, [
        el("span", { text: d }),
        el("span", { class: "chip-x", title: "Удалить", text: "✕", onclick: () => remove(d) }),
      ]),
    );
  }
}

function renderDefault(domains) {
  const list = $("#wl-default-list");
  list.innerHTML = "";
  $("#wl-default-count").textContent = String(domains.length);
  if (!domains.length) {
    list.append(el("li", { class: "empty-note", text: "Базовый список пуст" }));
    return;
  }
  for (const d of domains) list.append(el("li", { class: "chip default", text: d }));
}

async function remove(domain) {
  try {
    await removeWhitelist(domain);
    toast(`${domain} удалён из whitelist (hup-reload)`, "success", 3500);
    reload();
  } catch (err) {
    toastError(err);
  }
}

async function add() {
  const input = $("#wl-new-domain");
  const domain = input.value.trim();
  if (!domain) { toast("Укажите домен", "error", 3000); return; }
  try {
    await addWhitelist(domain);
    toast(`${domain} добавлен в whitelist (hup-reload)`, "success", 3500);
    input.value = "";
    reload();
  } catch (err) {
    toastError(err);
  }
}

export function reloadWhitelist() {
  return reload();
}

export function initWhitelist() {
  $("#wl-add").addEventListener("click", add);
  $("#wl-new-domain").addEventListener("keydown", (e) => { if (e.key === "Enter") add(); });
}
