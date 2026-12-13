// Центральное состояние + SSE (/api/events): события log / status / error / ping / probe_result / probe_cycle / direct_ok / lock / unlock.
// Служебный kind "reconnect" — НЕ SSE-событие, а эмиссия при open после обрыва (см. initEvents).
// EventSource реконнектит сам; подписчики — колбэки по типу события.

import { getStatus } from "./api.js";
import { detectPhaseFromLine } from "./dom.js";

/** @type {Record<string, Set<Function>>} */
const listeners = {
  log: new Set(),
  status: new Set(),
  error: new Set(),
  probe_result: new Set(),
  probe_cycle: new Set(),
  direct_ok: new Set(),
  lock: new Set(),
  unlock: new Set(),
  reconnect: new Set(),
};

/** Текущий статус движка (аналог GET /api/status.data) */
export const state = {
  status: null,       // объект ответа /api/status
  phase: "idle",      // learning-фаза: idle|learning|running|unlocked
  sseConnected: false,
  // «Грязные» флаги: какие данные страницы устарели из-за событий, которые ещё
  // не привели к перезагрузке (напр. lock/unlock пришли, пока открыта модалка).
  // Инвариант: после эмиссии "reconnect" флаги сбрасываются — подписчики
  // "reconnect" перечитывают данные и восстанавливают актуальность.
  dirty: { locked: false },
};

/**
 * Подписка на события.
 * @param {"log"|"status"|"error"|"probe_result"|"probe_cycle"|"direct_ok"|"lock"|"unlock"|"reconnect"} kind
 * @param {Function} cb  — для log: ({line, ts}); для status: (status); для error: (message);
 *   для probe_result/probe_cycle: (payload события проб); для direct_ok: ({target, askey, direct_ok});
 *   для lock: ({domain, strategy}); для unlock: ({domain}); для reconnect: без payload,
 *   вызывается при восстановлении SSE после обрыва (первый open его не даёт)
 */
export function subscribe(kind, cb) {
  listeners[kind].add(cb);
  return () => listeners[kind].delete(cb);
}

function emit(kind, payload) {
  for (const cb of listeners[kind]) {
    try { cb(payload); } catch (err) { console.error("listener error", err); }
  }
}

/** Применить новый статус: стора + событие подписчикам + фаза. */
function applyStatus(newStatus) {
  if (newStatus && typeof newStatus === "object") {
    state.status = newStatus;
    // движок остановлен → активность обучения гасим в idle
    if (newStatus.running === false && newStatus.phase === "stopped") {
      state.phase = "idle";
    }
    emit("status", newStatus);
  }
}

/** Применить строку лога: обновление фазы (донор-эвристика) + событие. */
function applyLogLine(line, ts) {
  const next = detectPhaseFromLine(line, state.phase);
  if (next) state.phase = next;
  emit("log", { line: String(line), ts: String(ts || "") });
}

/** Первичная загрузка статуса + подключение SSE. Вызывается один раз из app.js. */
export async function initEvents() {
  try {
    const s = await getStatus();
    state.status = s.data || s;
    emit("status", state.status);
  } catch { /* начнём без статуса — покажем «Остановлен» */ }

  const es = new EventSource("/api/events");
  // Первый open — первичное подключение (стартовый status придёт первым SSE-чанком,
  // страницы и так инициализируются); любой следующий open — реконнект после обрыва.
  let hadConnection = false;
  es.addEventListener("open", () => {
    state.sseConnected = true;
    if (hadConnection) {
      // Инвариант реконнекта: события, пришедшие в окно между обрывом и
      // восстановлением связи, потеряны безвозвратно (сервер шлёт только
      // стартовый status, lock/unlock не повторяет). Поэтому дёргаем подписчиков
      // "reconnect" — они перечитывают данные — и ТОЛЬКО после них сбрасываем
      // «грязные» флаги.
      emit("reconnect");
      state.dirty.locked = false;
    }
    hadConnection = true;
  });
  es.addEventListener("ping", () => { state.sseConnected = true; });
  es.addEventListener("log", (e) => {
    try {
      const d = JSON.parse(e.data);
      applyLogLine(d.line, d.ts);
    } catch { /* битая строка — игнорируем */ }
  });
  es.addEventListener("status", (e) => {
    try {
      applyStatus(JSON.parse(e.data));
    } catch { /* ignore */ }
  });
  es.addEventListener("error", (e) => {
    // SSE event: error от бэкенда — не путать с es.onerror
    try {
      const d = JSON.parse(e.data);
      emit("error", d.message || "Ошибка оркестратора");
    } catch { /* ignore */ }
  });
  es.addEventListener("probe_result", (e) => {
    try { emit("probe_result", JSON.parse(e.data)); } catch { /* ignore */ }
  });
  es.addEventListener("probe_cycle", (e) => {
    try { emit("probe_cycle", JSON.parse(e.data)); } catch { /* ignore */ }
  });
  es.addEventListener("direct_ok", (e) => {
    try { emit("direct_ok", JSON.parse(e.data)); } catch { /* ignore */ }
  });
  es.addEventListener("lock", (e) => {
    try {
      const d = JSON.parse(e.data);
      // Инвариант: пока подписчики не отреагировали, страница «Локи» устарела.
      state.dirty.locked = true;
      emit("lock", d);
    } catch { /* ignore */ }
  });
  es.addEventListener("unlock", (e) => {
    try {
      const d = JSON.parse(e.data);
      state.dirty.locked = true;
      emit("unlock", d);
    } catch { /* ignore */ }
  });
  es.onerror = () => { state.sseConnected = false; };

  // страховка: периодический опрос статуса, если SSE молчит
  setInterval(async () => {
    try {
      const s = await getStatus();
      applyStatus(s.data || s);
    } catch { /* сервер недоступен — ждём реконнекта */ }
  }, 20000);
}
