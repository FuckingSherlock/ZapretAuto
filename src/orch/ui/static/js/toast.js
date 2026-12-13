// Тосты-уведомления (правый нижний угол).

import { $, el } from "./dom.js";

/**
 * Показать тост.
 * @param {"error"|"success"|"info"} kind
 * @param {string} message
 * @param {number} ttlMs время жизни
 */
export function toast(message, kind = "error", ttlMs = 5000) {
  const container = $("#toast-container");
  const t = el("div", { class: `toast ${kind}` });
  t.textContent = message;
  container.append(t);
  // small delay, чтобы transition сработал
  requestAnimationFrame(() => t.classList.add("show"));
  setTimeout(() => {
    t.classList.remove("show");
    setTimeout(() => t.remove(), 250);
  }, ttlMs);
}

/** Стандартный показ ApiError */
export function toastError(err) {
  const msg = err && err.message ? err.message : "Неизвестная ошибка";
  toast(msg, "error");
}
