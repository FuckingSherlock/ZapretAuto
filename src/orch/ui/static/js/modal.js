// Модальные подтверждения. confirmModal(text, opts) → Promise<boolean>.

import { $ } from "./dom.js";

/**
 * Модальное подтверждение.
 * @param {string} text
 * @param {object} opts {title, okLabel}
 * @returns {Promise<boolean>} true — подтверждено
 */
export function confirmModal(text, { title = "Подтверждение", okLabel = "Подтвердить" } = {}) {
  return new Promise((resolve) => {
    const overlay = $("#confirm-overlay");
    $("#confirm-title").textContent = title;
    $("#confirm-text").textContent = text;
    $("#confirm-ok").textContent = okLabel;

    overlay.classList.remove("hidden");

    /** @param {boolean} result */
    const finish = (result) => {
      overlay.classList.add("hidden");
      $("#confirm-ok").removeEventListener("click", onOk);
      $("#confirm-cancel").removeEventListener("click", onCancel);
      overlay.removeEventListener("click", onBackdrop);
      document.removeEventListener("keydown", onKey);
      resolve(result);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);
    const onBackdrop = (e) => { if (e.target === overlay) finish(false); };
    const onKey = (e) => {
      if (e.key === "Escape") finish(false);
      if (e.key === "Enter") { e.preventDefault(); finish(true); }
    };

    $("#confirm-ok").addEventListener("click", onOk);
    $("#confirm-cancel").addEventListener("click", onCancel);
    overlay.addEventListener("click", onBackdrop);
    document.addEventListener("keydown", onKey);
    $("#confirm-ok").focus();
  });
}

/** @returns {Promise<"keep"|"recalculate"|null>} */
export function confirmReset() {
  const dialog = $("#reset-dialog");
  const checkbox = $("#reset-order");
  checkbox.checked = false;
  dialog.returnValue = "";
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => {
      if (dialog.returnValue !== "reset") return resolve(null);
      resolve(checkbox.checked ? "recalculate" : "keep");
    }, { once: true });
    dialog.showModal();
  });
}

/** Открыта ли сейчас модалка подтверждения (экранирует перезагрузки страниц). */
export function isModalOpen() {
  return $("#reset-dialog").open || !$("#confirm-overlay").classList.contains("hidden");
}

/** Текст предупреждения для операций, рестартящих движок (UDP-локи сбрасываются). */
export const RESTART_WARNING =
  "Движок будет перезапущен. UDP-локи (голос) сбросятся — нужен перезаход в канал.";
