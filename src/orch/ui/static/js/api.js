// Обёртка над REST API (контракт docs/api-contract.md).
// Ответы: {ok: true|false, data|error, ...}; ошибки движка не рвут соединение (500 + {ok:false}).

export class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

/** Вытащить человекочитаемое сообщение об ошибке из payload {error: {...}|"..."} */
function errorText(payload, fallback) {
  const e = payload && payload.error;
  if (e === null || e === undefined) return fallback;
  if (typeof e === "string") return e;
  if (typeof e === "object") {
    for (const key of ["message", "detail", "error", "text"]) {
      if (typeof e[key] === "string" && e[key]) return e[key];
    }
    try { return JSON.stringify(e); } catch { /* ignore */ }
  }
  return fallback;
}

/**
 * Универсальный запрос. Мутации оркестратора long-running, поэтому таймаут большой.
 * Возвращает объект ответа как есть (data может лежать и в top-level: pid, restarted, imported).
 */
export async function api(path, { method = "GET", body = null, params = null, timeoutMs = 120000 } = {}) {
  let url = path;
  if (params) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      for (const value of Array.isArray(v) ? v : [v]) {
        if (value !== null && value !== undefined && value !== "") qs.append(k, String(value));
      }
    }
    const q = qs.toString();
    if (q) url += (url.includes("?") ? "&" : "?") + q;
  }

  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }

  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  opts.signal = ctrl.signal;

  let res;
  try {
    res = await fetch(url, opts);
  } catch (err) {
    if (err.name === "AbortError") throw new ApiError(`Таймаут запроса ${path}`, 0, null);
    throw new ApiError(`Нет связи с API (${path})`, 0, null);
  } finally {
    clearTimeout(timer);
  }

  let payload = null;
  const text = await res.text();
  if (text) {
    try { payload = JSON.parse(text); } catch { payload = null; }
  }

  if (!res.ok || payload === null || payload.ok === false) {
    throw new ApiError(errorText(payload, `Ошибка запроса ${path} (HTTP ${res.status})`), res.status, payload);
  }
  return payload;
}

/* ---------------- Engine / status ---------------- */

export const getStatus = () => api("/api/status", { timeoutMs: 15000 });
export const engineStart = () => api("/api/engine/start", { method: "POST" });
export const engineStop = () => api("/api/engine/stop", { method: "POST" });
export const engineRestart = () => api("/api/engine/restart", { method: "POST" });
export const resetLearned = (order = "keep") =>
  api("/api/learned/reset", { method: "POST", body: { order } });
export const importZapretGui = () => api("/api/import/zapretgui", { method: "POST" });

/* ---------------- Экземпляры движка ([engines], docs/engine-instances.md) ---------------- */

/** Статус экземпляров: {enabled, primary, instances: {name: {...}}} */
export const getEngines = () => api("/api/engines", { timeoutMs: 15000 });

export const engineInstanceStart = (name) =>
  api(`/api/engines/${encodeURIComponent(name)}/start`, { method: "POST" });

export const engineInstanceStop = (name) =>
  api(`/api/engines/${encodeURIComponent(name)}/stop`, { method: "POST" });

export const engineInstanceRestart = (name) =>
  api(`/api/engines/${encodeURIComponent(name)}/restart`, { method: "POST" });

/** Тумблер экземпляра: POST {enabled, persist}; persist=true (по умолчанию) пишет в config.toml */
export const engineInstanceSetEnabled = (name, enabled, persist = true) =>
  api(`/api/engines/${encodeURIComponent(name)}/enable`, {
    method: "POST",
    body: { enabled, persist },
  });

// Живой признак страницы (телеметрия для /api/app/heartbeat).
export const appHeartbeat = () => api("/api/app/heartbeat", { method: "POST", timeoutMs: 3000 });

// Выход из приложения: демон может оборвать соединение, не ответив, —
// поэтому таймаут короткий; сетевой ApiError (status 0) трактовать как успех.
export const appExit = () => api("/api/app/exit", { method: "POST", timeoutMs: 3000 });

/* ---------------- Логи (история) ---------------- */

export const getLogs = () => api("/api/logs", { timeoutMs: 15000 });
export const getLogTail = (logId, maxBytes = 1048576) =>
  api(`/api/logs/${encodeURIComponent(logId)}`, { params: { max_bytes: maxBytes }, timeoutMs: 30000 });
export const deleteLog = (logId) => api(`/api/logs/${encodeURIComponent(logId)}`, { method: "DELETE" });
export const clearLogs = () => api("/api/logs/clear", { method: "POST" });

/* ---------------- Locked ---------------- */

export const getLocked = (filter = "", askey = "") =>
  api("/api/locked", { params: { filter, askey }, timeoutMs: 15000 });
export const addLocked = (domain, askey, strategy) =>
  api("/api/locked", { method: "POST", body: { domain, askey, strategy } });
export const removeLocked = (domain, askey) =>
  api("/api/locked", { method: "DELETE", body: { domain, askey } });

/* ---------------- Blocked ---------------- */

export const getBlocked = (filter = "") =>
  api("/api/blocked", { params: { filter }, timeoutMs: 15000 });
export const addBlocked = (domain, strategy) =>
  api("/api/blocked", { method: "POST", body: { domain, strategy } });
export const removeBlocked = (domain, strategy) =>
  api("/api/blocked", { method: "DELETE", body: { domain, strategy } });

/* ---------------- Whitelist ---------------- */

export const getWhitelist = () => api("/api/whitelist", { timeoutMs: 15000 });
export const addWhitelist = (domain) =>
  api("/api/whitelist", { method: "POST", body: { domain } });
export const removeWhitelist = (domain) =>
  api("/api/whitelist", { method: "DELETE", body: { domain } });

/* ---------------- Рейтинги / история ---------------- */

export const getRatings = (limit = 100, q = "", include = []) =>
  api("/api/ratings", { params: { limit, q, include }, timeoutMs: 15000 });
export const clearHistory = (domain = null) =>
  api("/api/history", { method: "DELETE", body: domain ? { domain } : {} });

/* ---------------- Настройки ---------------- */

export const getSettings = () => api("/api/settings", { timeoutMs: 15000 });
export const putSettings = (patch) =>
  api("/api/settings", { method: "PUT", body: patch });

/** Отдельно от настроек проб: сохранённый выбор и необходимость рестарта движка. */
export const getPassFirst = () => api("/api/pass-first", { timeoutMs: 15000 });
export const putPassFirst = (enabled) =>
  api("/api/pass-first", { method: "PUT", body: { enabled }, timeoutMs: 15000 });

/* ---------------- Пробы (docs/probes-and-priors.md §5) ---------------- */

export const probesStatus = () => api("/api/probes/status", { timeoutMs: 15000 });

export const probesResults = (limit = 200, mode = "") =>
  api("/api/probes/results", { params: { limit, mode }, timeoutMs: 15000 });

/** Разовый цикл проб (синхронный на бэкенде, может идти долго) */
export const probesRun = () => api("/api/probes/run", { method: "POST", timeoutMs: 300000 });

export const probesGetConfig = () => api("/api/probes/config", { timeoutMs: 15000 });

export const probesPutConfig = (cfg) =>
  api("/api/probes/config", { method: "PUT", body: cfg, timeoutMs: 15000 });

/**
 * Ручная проверка цели напрямую: POST /api/probes/check {target, mode}.
 * Ответ: {ok, result: {ts, target, mode, ok, rtt_ms, detail, strategy}}.
 * Если ручки ещё нет (404/500) — обычный ApiError, UI покажет тост ошибки.
 * Если бэк вернул {ok: false, result: {...}} (проба не прошла, но ручка есть) —
 * не считаем это ошибкой API, возвращаем payload как есть.
 *
 * @param {string} target — хост или IP, например "youtube.com"
 * @param {"baseline"|"verified"} mode
 */
export const probesCheck = (target, mode) =>
  api("/api/probes/check", { method: "POST", body: { target, mode }, timeoutMs: 60000 })
    .catch((err) => {
      if (err instanceof ApiError && err.payload && err.payload.result) return err.payload;
      throw err;
    });

/**
 * Достаёт объект результата пробы из ответа /api/probes/check
 * (формы: {result}, {data: {result}}, {data: {…}}, сам объект результата).
 * @returns {{ts?: number, target?: string, mode?: string, ok?: boolean, rtt_ms?: number|null, detail?: string, strategy?: number|null}|null}
 */
export function probeResultOf(payload) {
  if (!payload || typeof payload !== "object") return null;
  if (payload.result && typeof payload.result === "object") return payload.result;
  const d = payload.data !== undefined ? payload.data : payload;
  if (d && typeof d === "object") {
    if (d.result && typeof d.result === "object") return d.result;
    if ("ok" in d || "detail" in d) return d;
  }
  return null;
}

/* ---------------- Приоры ---------------- */

export const priorsGet = () => api("/api/priors", { timeoutMs: 15000 });

export const priorsReset = () => api("/api/priors/reset", { method: "POST" });

export const priorsDetect = () => api("/api/priors/detect_network", { method: "POST", timeoutMs: 60000 });

/* ---------------- DNS-политика (docs/dns-policy.md) ---------------- */

/** Статус DNS-детектора: режим, последние [DNS-MISMATCH], пиннинг */
export const getDnsStatus = () => api("/api/dns/status", { timeoutMs: 15000 });

/* ---------------- Парковка ---------------- */

export const parkedList = () => api("/api/parked", { timeoutMs: 15000 });

export const parkedUnpark = (target) =>
  api("/api/parked/unpark", { method: "POST", body: { target } });

/* ---------------- Процессы (process-rules: GET/PUT /api/process-rules, POST add|remove|toggle|run, GET status) ---------------- */

export const processRulesGet = () => api("/api/process-rules", { timeoutMs: 15000 });

/** @param {{enabled?: boolean, interval_sec?: number, rules: Array<{name: string, pattern: string, enabled: boolean}>}} payload */
export const processRulesPut = (payload) =>
  api("/api/process-rules", { method: "PUT", body: payload, timeoutMs: 15000 });

export const processRulesAdd = (name, pattern, enabled = true) =>
  api("/api/process-rules/add", { method: "POST", body: { name, pattern, enabled } });

export const processRulesRemove = (name) =>
  api("/api/process-rules/remove", { method: "POST", body: { name } });

export const processRulesToggle = (name, enabled) =>
  api("/api/process-rules/toggle", { method: "POST", body: { name, enabled } });

export const processRulesStatus = () => api("/api/process-rules/status", { timeoutMs: 15000 });

/** Ручной цикл резолва (может идти долго: сбор сокетов + запись файла + hup) */
export const processRulesRun = () => api("/api/process-rules/run", { method: "POST", timeoutMs: 120000 });

/* ---------------- Политика по процессам (docs/process-attribution.md §5) ---------------- */

/** Наблюдаемые процессы: {processes: [{name, pid, connections, last_seen, policy}]}, "auto" — без явной политики */
export const getProcessesObserved = (limit = 500) =>
  api("/api/processes/observed", { params: { limit }, timeoutMs: 15000 });

export const getProcessPolicies = () => api("/api/process-policies", { timeoutMs: 15000 });

/** PUT {enabled?, policies} → {ok}; регенерация lua-init + рестарт движка, ошибка валидации — 400 ApiError */
export const saveProcessPolicies = (payload) =>
  api("/api/process-policies", { method: "PUT", body: payload, timeoutMs: 15000 });

/* ---------------- Каталог стратегий (strategies-catalog: GET catalog, POST import|toggle) ---------------- */

/** Каталог из установленного оригинала: {ok, entries: [{key, catalog, name, author, description, label, args, enabled, target_askey}], counts, enabled_count} */
export const getStrategyCatalog = () => api("/api/strategies/catalog", { timeoutMs: 15000 });

/** Импорт каталога из strategies-блобов установленного оригинала (перечитывает блобы, может идти долго) */
export const importStrategyCatalog = () =>
  api("/api/strategies/catalog/import", { method: "POST", timeoutMs: 120000 });

/** Включить/выключить стратегию каталога (применяется при следующем старте движка) */
export const toggleStrategyCatalogEntry = (catalog, key, enabled) =>
  api("/api/strategies/catalog/toggle", { method: "POST", body: { catalog, key, enabled } });
