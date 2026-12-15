// Страница «Настройки»: GET/PUT /api/settings, секции [probes]/[priors]
// (GET/PUT /api/probes/config + priors_* в /api/settings, чтение приоров из /api/priors),
// проверка зеркала (GET /api/status), импорт обучения из zapretgui (POST /api/import/zapretgui).

import { $, setLoading } from "../dom.js";
import {
  getSettings,
  putSettings,
  getStatus,
  importZapretGui,
  engineRestart,
  probesGetConfig,
  probesPutConfig,
  priorsGet,
} from "../api.js";
import { toast, toastError } from "../toast.js";
import { confirmModal, RESTART_WARNING } from "../modal.js";
import { syncPassFirst } from "./orchestrator.js";

function dataOf(payload) {
  return payload && payload.data !== undefined ? payload.data : payload;
}

async function loadSettings() {
  const page = $("#page-settings");
  setLoading(page, true);
  try {
    const s = dataOf(await getSettings()) || {};
    $("#set-strict").checked = !!s.strict_detection;
    $("#set-keepdebug").checked = !!s.keep_debug_file;
    $("#set-discord-restart").checked = !!s.auto_restart_on_discord_fail;
    $("#set-discord-fails").value = s.discord_fails_for_restart ?? 3;
    $("#set-lock-successes").value = s.lock_successes ?? 3;
    $("#set-unlock-fails").value = s.unlock_fails ?? 3;
    $("#set-hostport").textContent = `${s.host || "127.0.0.1"}:${s.port || 8790}`;
  } catch (err) {
    toastError(err);
  } finally {
    setLoading(page, false);
  }
}

/**
 * Секция [probes] читается/ пишется через GET/PUT /api/probes/config (docs/probes-and-priors.md §5).
 * Ключи [priors] — через расширение /api/settings (priors_*); если бэкенд их не вернул,
 * берём значения из GET /api/priors (enabled / park_after_fails / park_hours) или дефолты.
 */
async function loadProbesPriors() {
  try {
    const cfg = dataOf(await probesGetConfig()) || {};
    $("#set-probes-enabled").checked = cfg.enabled !== false;
    $("#set-probes-interval").value = cfg.interval_sec ?? 30;
    $("#set-probes-concurrency").value = cfg.concurrency ?? 24;
    $("#set-probes-timeout").value = cfg.timeout_sec ?? 5;
    $("#set-probes-max-targets").value = cfg.max_targets ?? 40;
  } catch (err) {
    toastError(err);
  }
  try {
    const s = dataOf(await getSettings()) || {};
    const pr = dataOf(await priorsGet()) || {};
    $("#set-priors-enabled").checked = (s.priors_enabled ?? pr.enabled) !== false;
    $("#set-priors-park-fails").value = s.priors_park_after_fails ?? pr.park_after_fails ?? 12;
    $("#set-priors-park-hours").value = s.priors_park_hours ?? pr.park_hours ?? 6;
  } catch (err) {
    toastError(err);
  }
}

async function saveSettings() {
  const patch = {
    strict_detection: $("#set-strict").checked,
    keep_debug_file: $("#set-keepdebug").checked,
    auto_restart_on_discord_fail: $("#set-discord-restart").checked,
    discord_fails_for_restart: clampInt($("#set-discord-fails").value, 1, 99),
    lock_successes: clampInt($("#set-lock-successes").value, 1, 99),
    unlock_fails: clampInt($("#set-unlock-fails").value, 1, 99),
    // секция [priors] — расширение /api/settings
    priors_enabled: $("#set-priors-enabled").checked,
    priors_park_after_fails: clampInt($("#set-priors-park-fails").value, 1, 999),
    priors_park_hours: clampInt($("#set-priors-park-hours").value, 1, 720),
  };
  // секция [probes] — отдельный маршрут /api/probes/config
  const probesCfg = {
    enabled: $("#set-probes-enabled").checked,
    interval_sec: clampInt($("#set-probes-interval").value, 5, 3600),
    concurrency: clampInt($("#set-probes-concurrency").value, 1, 128),
    timeout_sec: clampInt($("#set-probes-timeout").value, 1, 60),
    max_targets: clampInt($("#set-probes-max-targets").value, 1, 500),
  };
  let saved = 0;
  try {
    await putSettings(patch);
    saved++;
  } catch (err) {
    toastError(err);
  }
  try {
    await probesPutConfig(probesCfg);
    saved++;
  } catch (err) {
    toastError(err);
  }
  if (saved === 2) {
    toast("Настройки сохранены (пороги применены к живому раннеру, [probes] — через /api/probes/config)", "success", 4000);
  } else if (saved === 1) {
    toast("Часть настроек не сохранилась — см. ошибку выше", "error", 5000);
  }
}

function clampInt(value, min, max) {
  const n = parseInt(value, 10);
  if (!Number.isFinite(n)) return min;
  return Math.min(max, Math.max(min, n));
}

/** GET /api/status → показать zapret_root и состояние зеркала движка */
async function checkMirror() {
  const btn = $("#btn-mirror-check");
  const stateBox = $("#mirror-state");
  stateBox.textContent = "Проверка…";
  btn.disabled = true;
  try {
    const st = dataOf(await getStatus()) || {};
    if (st.workspace) {
      $("#set-zapret-root").textContent = st.workspace.install_root || "—";
    }
    const ws = st.workspace || {};
    const diff = Array.isArray(ws.mirror_diff) ? ws.mirror_diff : [];
    if (ws.mirror_ok === true && diff.length === 0) {
      stateBox.innerHTML = '<span class="mirror-ok">✓ Зеркало синхронизировано</span>';
    } else if (diff.length) {
      const items = diff
        .map((d) => (typeof d === "string" ? d : (d.path || d.file || JSON.stringify(d))))
        .map((s) => String(s))
        .map((s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"))
        .join("<br>");
      stateBox.innerHTML =
        `<span class="mirror-bad">✗ Расхождения зеркала (${diff.length}) — будет пересинка при старте:</span><br>${items}`;
    } else {
      stateBox.innerHTML = '<span class="mirror-ok">✓ Зеркало в порядке</span>';
    }
  } catch (err) {
    stateBox.innerHTML = "";
    toastError(err);
  } finally {
    btn.disabled = false;
  }
}

/** POST /api/import/zapretgui — разовый импорт обучения из установки zapretgui */
async function importFromZg() {
  const ok = await confirmModal(
    "Данные обучения (локи, блокировки, история, whitelist) будут заменены текущими данными zapretgui. " +
    "Установка читается только для чтения. Рекомендуется сначала сделать бэкап.",
    { title: "Импорт из zapretgui?", okLabel: "⬇ Импортировать" },
  );
  if (!ok) return;
  const btn = $("#btn-import-zg");
  btn.disabled = true;
  try {
    const res = await importZapretGui();
    const imported = res.imported || (res.data && res.data.imported);
    toast(`Импорт завершён: ${JSON.stringify(imported ?? "ok")}`, "success", 6000);
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
  }
}

/** POST /api/engine/restart — рестарт живого движка (с предупреждением про UDP-локи) */
async function restartEngine() {
  const ok = await confirmModal(RESTART_WARNING, { title: "Рестарт движка?", okLabel: "🔁 Рестарт" });
  if (!ok) return;
  const btn = $("#btn-engine-restart");
  btn.disabled = true;
  try {
    await engineRestart();
    toast("Движок перезапускается", "success", 3500);
    await syncPassFirst();
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
  }
}

export function loadSettingsPage() {
  return Promise.all([loadSettings(), loadProbesPriors(), checkMirror()]);
}

export function initSettings() {
  $("#settings-save").addEventListener("click", saveSettings);
  $("#btn-mirror-check").addEventListener("click", checkMirror);
  $("#btn-import-zg").addEventListener("click", importFromZg);
  $("#btn-engine-restart").addEventListener("click", restartEngine);
}
