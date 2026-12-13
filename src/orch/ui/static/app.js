// Точка входа: роутер по левой навигации, ленивые загрузки данных страниц, SSE-инициализация.

import { $, $$ } from "./js/dom.js";
import { initEvents } from "./js/events.js";
import { api, appHeartbeat } from "./js/api.js";
import { toast } from "./js/toast.js";
import { initOrchestrator } from "./js/pages/orchestrator.js";
import { initLocked, reloadLocked } from "./js/pages/locked.js";
import { initBlocked, reloadBlocked } from "./js/pages/blocked.js";
import { initWhitelist, reloadWhitelist } from "./js/pages/whitelist.js";
import { initRatings, reloadRatings } from "./js/pages/ratings.js";
import { initLogs, reloadLogs } from "./js/pages/logs.js";

import { initProbes, reloadProbes } from "./js/pages/probes.js";

import { initStrategies, reloadStrategies } from "./js/pages/strategies.js";
import { initProcesses, reloadProcesses } from "./js/pages/processes.js";
import { initSettings, loadSettingsPage } from "./js/pages/settings.js";

const APP_VERSION = "v0.1.1";

/** Загрузчики данных по страницам (вызываются при каждом входе на страницу) */
const pageLoaders = {
  orchestrator: null, // живёт на SSE, отдельной загрузки не требует
  locked: reloadLocked,
  blocked: reloadBlocked,
  whitelist: reloadWhitelist,
  ratings: reloadRatings,
  logs: reloadLogs,
  probes: reloadProbes,
  strategies: reloadStrategies,
  processes: reloadProcesses,
  settings: loadSettingsPage,
};

const loadedOnce = new Set();

/** Переключение активной страницы */
function showPage(name) {
  for (const p of $$(".page")) p.classList.toggle("hidden", p.dataset.page !== name);
  for (const li of $$(".nav-item")) li.classList.toggle("active", li.dataset.page === name);

  const loader = pageLoaders[name];
  if (loader && !loadedOnce.has(name)) {
    loadedOnce.add(name);
    loader().catch((err) => console.error("page load failed", err));
  }
}

function initRouter() {
  for (const li of $$(".nav-item")) {
    li.addEventListener("click", () => showPage(li.dataset.page));
  }
  showPage("orchestrator");
}

function initBurger() {
  $("#btn-burger").addEventListener("click", () => {
    document.querySelector(".layout").classList.toggle("nav-collapsed");
  });
}

function initHeartbeat() {
  // Телеметрия страницы (/api/app/heartbeat): с треем приложение не гаснет
  // ни по окну, ни по heartbeat — эндпоинт оставлен как живой признак UI.
  const beat = () => appHeartbeat().catch(() => {});
  beat();
  setInterval(beat, 15000);
}

function githubUpdateUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value);
    const allowed = url.protocol === "https:" && url.origin === "https://github.com" && !url.username && !url.password;
    return allowed ? url.href : null;
  } catch {
    return null;
  }
}

function initUpdates() {
  const button = $("#btn-check-update");
  const status = $("#app-update-status");
  const link = $("#app-update-link");
  const version = $("#app-version");
  const deltaButton = $("#btn-apply-update");
  const labels = {
    disabled: "Проверка отключена",
    idle: "",
    checking: "Проверяем…",
    current: "Обновлений нет",
    available: "Доступно обновление",
    unpublished: "Релиз не опубликован",
    error: "Ошибка проверки",
  };
  let timer;
  let generation = 0;
  let pendingManual = false;
  let latestState = "idle";
  let delta = { state: "idle" };
  let deltaTimer;

  function renderDelta() {
    const active = delta.state === "downloading" || delta.state === "ready";
    deltaButton.classList.toggle("hidden", latestState !== "available" && !active && delta.state !== "error");
    deltaButton.disabled = delta.state === "downloading" || delta.state === "applying";
    deltaButton.textContent = delta.state === "ready" ? "Установить и перезапустить" :
      delta.state === "downloading" ? "Загрузка…" : "Подготовить обновление";
    if (delta.state === "downloading" || delta.state === "ready" || delta.state === "error") {
      status.textContent = delta.message || (delta.state === "ready" ? "Обновление готово" : "");
      status.title = delta.message || "";
    }
  }

  async function refreshDelta() {
    clearTimeout(deltaTimer);
    try {
      const payload = await api("/api/app/update/delta", { timeoutMs: 15000 });
      delta = payload.data ?? payload;
      renderDelta();
      deltaTimer = setTimeout(refreshDelta, delta.state === "downloading" ? 1000 : 60000);
    } catch (error) {
      delta = { state: "error", message: error.message };
      renderDelta();
      deltaTimer = setTimeout(refreshDelta, 60000);
    }
  }

  deltaButton.addEventListener("click", async () => {
    clearTimeout(deltaTimer);
    const installing = delta.state === "ready";
    deltaButton.disabled = true;
    try {
      const payload = await api(installing ? "/api/app/update/delta/apply" : "/api/app/update/delta/start", {
        method: "POST",
        timeoutMs: 15000,
      });
      delta = payload.data ?? payload;
      renderDelta();
      if (!installing) deltaTimer = setTimeout(refreshDelta, 1000);
    } catch (error) {
      delta = { state: "error", message: error.message };
      renderDelta();
      toast(error.message, "error");
    }
  });

  function render(update) {
    latestState = update.state;
    if (update.current_version) version.textContent = update.current_version;

    const checking = update.state === "checking";
    button.disabled = checking;
    button.setAttribute("aria-busy", String(checking));

    const available = update.state === "available";
    const download = available ? githubUpdateUrl(update.download_url) : null;
    const destination = download || (available ? githubUpdateUrl(update.release_url) : null);
    link.classList.toggle("hidden", !destination);
    if (destination) {
      link.href = destination;
      const action = download ? "Скачать" : "Релиз";
      link.textContent = update.latest_version ? action + " " + update.latest_version : action;
    } else {
      link.removeAttribute("href");
    }
    const label = destination ? "" : (labels[update.state] ?? "");
    if (status.textContent !== label) status.textContent = label;
    status.title = update.message || "";
    renderDelta();
  }

  async function refresh(manual = false) {
    if (manual) {
      generation += 1;
      pendingManual = true;
      clearTimeout(timer);
      render({ state: "checking" });
    }
    const request = generation;
    let update;
    try {
      const payload = await api(manual ? "/api/app/update/check" : "/api/app/update", {
        method: manual ? "POST" : "GET",
        timeoutMs: 15000,
      });
      update = payload.data ?? payload;
    } catch (error) {
      update = { state: "error", message: error.message };
    }
    if (request !== generation) return;

    render(update);
    const checking = update.state === "checking";
    if (pendingManual && !checking) {
      pendingManual = false;
      const message = update.message || labels[update.state];
      if (message) toast(message, update.state === "error" ? "error" : "info");
    }
    timer = setTimeout(refresh, checking ? 1000 : 60000);
  }

  button.addEventListener("click", () => refresh(true));
  refresh();
  refreshDelta();
}

function main() {
  $("#app-version").textContent = APP_VERSION;

  initOrchestrator();
  initLocked();
  initBlocked();
  initWhitelist();
  initRatings();
  initLogs();
  initProbes();
  initStrategies();
  initProcesses();
  initSettings();

  initRouter();
  initBurger();
  initHeartbeat();
  initUpdates();
  initEvents(); // async; начальный статус приходит через подписку
}

document.addEventListener("DOMContentLoaded", main);
