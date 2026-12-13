// Страница «Стратегии»: каталог стратегий из установленного оригинала Zapret.
// Ручки бэкенда: GET /api/strategies/catalog, POST /api/strategies/catalog/import,
// POST /api/strategies/catalog/toggle. Включённые добавляются в конец соответствующего
// circular-блока при следующем старте движка (hup/рестарт не требуется).

import { $, el, setLoading } from "../dom.js";
import { getStrategyCatalog, importStrategyCatalog, toggleStrategyCatalogEntry } from "../api.js";
import { toast, toastError } from "../toast.js";

/** Кап рендера: если после фильтра строк больше — показываем первые RENDER_CAP и плашку-подсказку */
const RENDER_CAP = 300;

/** Порядок чипов-счётчиков каталогов */
const CATALOG_ORDER = ["tcp", "http80", "udp", "voice"];

/** Последний загруженный каталог и счётчики */
let entries = [];
let counts = {};
let enabledCount = 0;

/** @param {object} payload ответ api() — достаём data, если обёртка {ok, data} */
function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

/* ---------------- Рендер ---------------- */

/** Чипы-счётчики: tcp/http80/udp/voice (всего) + включено */
function renderCounts() {
  const box = $("#str-counts");
  box.innerHTML = "";
  for (const name of CATALOG_ORDER) {
    box.append(el("li", { class: "chip default", text: `${name} ${counts[name] ?? 0}` }));
  }
  box.append(el("li", { class: "chip accent", text: `включено ${enabledCount}` }));
}

/** Фильтр по name+key+author (lowercase includes) */
function filteredEntries() {
  const q = $("#str-filter").value.trim().toLowerCase();
  if (!q) return entries;
  return entries.filter((e) =>
    String(e.name ?? "").toLowerCase().includes(q) ||
    String(e.key ?? "").toLowerCase().includes(q) ||
    String(e.author ?? "").toLowerCase().includes(q),
  );
}

/** Таблица каталога (не более RENDER_CAP строк за раз) */
function renderList() {
  const list = filteredEntries();
  const body = $("#str-body");
  body.innerHTML = "";
  $("#str-empty").classList.toggle("hidden", list.length > 0);

  const capNote = $("#str-capped");
  capNote.classList.toggle("hidden", list.length <= RENDER_CAP);
  if (list.length > RENDER_CAP) {
    capNote.textContent = `Показано ${RENDER_CAP} из ${list.length} — уточните фильтр`;
  }

  for (const e of list.slice(0, RENDER_CAP)) {
    const cb = el("input", {
      type: "checkbox",
      title: "Включить/выключить (применится при следующем старте движка)",
    });
    cb.checked = !!e.enabled;
    cb.addEventListener("change", () => onToggle(e, cb));
    const author = String(e.author ?? "");
    body.append(
      el("tr", { "data-catalog": String(e.catalog ?? ""), "data-key": String(e.key ?? "") }, [
        el("td", { class: "mono-cell", text: String(e.key ?? "") }),
        el("td", { text: String(e.name ?? "") }),
        el("td", {}, [el("span", { class: "tag", text: String(e.catalog ?? "") })]),
        e.label
          ? el("td", {}, [el("span", { class: "tag user", text: String(e.label) })])
          : el("td", { class: "cell-muted", text: "—" }),
        el("td", { class: "cell-muted", text: author || "—" }),
        el("td", {}, [cb]),
      ]),
    );
  }
}

/* ---------------- Загрузка ---------------- */

async function reload() {
  const page = $("#page-strategies");
  setLoading(page, true);
  try {
    const data = dataOf(await getStrategyCatalog()) || {};
    entries = Array.isArray(data.entries) ? data.entries : [];
    counts = data.counts && typeof data.counts === "object" ? data.counts : {};
    enabledCount = Number(data.enabled_count ?? entries.filter((e) => e.enabled).length);
    renderCounts();
    renderList();
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(page, false);
  }
}

/* ---------------- Действия ---------------- */

/** Чекбокс строки → POST toggle; при ошибке возвращаем чекбокс и обновляем счётчик */
async function onToggle(entry, cb) {
  const enabled = cb.checked;
  try {
    const data = dataOf(await toggleStrategyCatalogEntry(entry.catalog, entry.key, enabled)) || {};
    entry.enabled = enabled;
    // счётчик включённых: доверяем ответу бэкенда (enabled_total), иначе пересчитываем локально
    enabledCount = data.enabled_total !== undefined && data.enabled_total !== null
      ? Number(data.enabled_total)
      : entries.filter((x) => x.enabled).length;
    renderCounts();
    toast(
      `«${entry.key}» ${enabled ? "включена" : "выключена"} — применится при следующем старте движка`,
      "success", 4000,
    );
  } catch (err) {
    cb.checked = !enabled;
    toastError(err);
  }
}

/** «↻ Импортировать каталог» → POST import (перечитывает strategies-блобов оригинала), затем перезагрузка */
async function onImport() {
  const btn = $("#str-import");
  btn.disabled = true;
  btn.textContent = "⏳ Импорт…";
  try {
    await importStrategyCatalog();
    toast("Каталог стратегий импортирован", "success", 4000);
    await reload();
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
    btn.textContent = "↻ Импортировать каталог";
  }
}

/* ---------------- Инициализация ---------------- */

/** Перезагрузить каталог (вызывается роутером при входе на страницу) */
export function reloadStrategies() {
  return reload();
}

export function initStrategies() {
  $("#str-import").addEventListener("click", onImport);
  $("#str-reload").addEventListener("click", () => reload());
  // Дебаунс не обязателен: фильтр локальный, рендер дешёвый
  $("#str-filter").addEventListener("input", renderList);
}
