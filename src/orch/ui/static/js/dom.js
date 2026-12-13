// Мелкие DOM-хелперы, общий для всех модулей.

/** querySelector-шорткат */
export function $(sel, root = document) {
  return root.querySelector(sel);
}

/** querySelectorAll → массив */
export function $$(sel, root = document) {
  return Array.from(root.querySelectorAll(sel));
}

/** Текстовое содержимое ячейки события лога из SSE: приоритет line, затем ts+line */
export function esc(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/** Создание элемента: el('div', {class: 'x', text: 'y'}) */
export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined) continue;
    if (k === "text") node.textContent = v;
    else if (k === "html") node.innerHTML = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) {
    if (c === null || c === undefined) continue;
    node.append(c);
  }
  return node;
}

/** Форматирование размера файла */
export function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}

/** Дебаунс */
export function debounce(fn, ms = 300) {
  let t = null;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

/** Показ/скрытие loading-строки внутри карточки */
export function setLoading(container, on, text = "Загрузка…") {
  let note = container.querySelector(".loading-note");
  if (on) {
    if (!note) {
      note = el("div", { class: "loading-note" });
      container.append(note);
    }
    note.textContent = text;
  } else if (note) {
    note.remove();
  }
}

/** Заголовок фазы (для карточки статуса): emoji + текст, как в доноре */
export const PHASES = {
  idle: { ico: "⏸", text: "IDLE - ожидание соединений" },
  learning: { ico: "🔄", text: "LEARNING - перебирает стратегии" },
  running: { ico: "✅", text: "RUNNING - работает на лучших стратегиях" },
  unlocked: { ico: "🔓", text: "UNLOCKED - переобучение (RST блокировка)" },
};

/**
 * Эвристика определения фазы из строки лога — перенос клиента
 * donor-логики detect_state_from_line (page_runtime.py):
 * LOCKED/PRELOADED → running; UNLOCKED → unlocked; RST/rotated → learning;
 * SUCCESS/FAIL при idle/unlocked → learning.
 */
export function detectPhaseFromLine(line, current) {
  if (line.includes("PRELOADED:") || line.includes("🔒") || line.includes("LOCKED:")) return "running";
  if (line.includes("🔓") || line.includes("UNLOCKED:")) return "unlocked";
  if (line.includes("RST detected") || line.toLowerCase().includes("rotated")) return "learning";
  if (line.includes("✓") || line.includes("SUCCESS:") || line.includes("✗") || line.includes("FAIL:")) {
    if (current === "idle" || current === "unlocked") return "learning";
    return null;
  }
  return null;
}
