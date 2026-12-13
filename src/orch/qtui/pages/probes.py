"""Страница «Пробы» Qt-GUI — перенос веб-страницы js/pages/probes.js 1:1.

Карта соответствия веб → Qt:

- ``#probes-status`` (status-diagnosis + meta)      → ``_diag_label`` + ``_meta_label``
- ``#probes-body`` (таблица результатов)            → ``_results_table``
- ``#probes-mode-filter`` / ``#probes-reload`` / ``#probes-run`` → комбобокс / кнопки тулбара
- ``#probe-check-target/-mode/-run`` (ручная проверка) → ``_check_input`` / ``_check_mode`` / ``_check_btn``
- ``#probes-net-profile`` + ``#probes-detect-net``   → ``_net_profile_label`` + кнопка «🌐 Определить»
- ``#priors-body`` + ``#priors-reset``               → ``_priors_table`` + кнопка «🗑 Сбросить приоры»
- ``#parked-body`` (Unpark)                          → ``_parked_table`` + кнопки «Unpark»
- SSE ``probe_result`` / ``probe_cycle`` / ``direct_ok`` → одноимённые сигналы bridge:
  новая проба → debounce-перезапрос результатов (500 мс), завершение цикла →
  статус + результаты (500 мс) + приоры (800 мс), direct_ok → статус.

ВСЕ обращения к сервису — только через call_service (op выполняется в
QThreadPool-воркере фундамента): страница импортирует get_service лишь чтобы
построить op-callable. Тосты веба → инлайн-зона статуса сверху страницы
(``_notify``), loading-note веба → ``_loading_label`` в карточке результатов.
Кнопки длительных операций (цикл проб — до минуты) блокируются до прихода
on_done/on_error, как disabled в вебе.

Цвета не хардкодим: семантические состояния выставляются dynamic-свойствами
(``state``, ``kind``, ``ok``, ``mode``) — их подхватывает orch/qtui/theme.qss.
Моноширинные ячейки — QFont("Consolas"), как требует контракт.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from orch.infra.logger import log
from orch.service.commands import get_service

# ---------------- константы-спеки (из js/pages/probes.js) ----------------

#: Beta-параметр априорного распределения (как beta_prior в [priors], дефолт 2.0)
BETA_PRIOR = 2.0
#: Сколько строк результатов запрашиваем (limit= у /api/probes/results)
RESULTS_LIMIT = 200
#: Сколько верхних строк приоров показываем
PRIORS_TOP = 30
#: Debounce перезапроса результатов после probe_result (мс, как в вебе)
RESULTS_DEBOUNCE_MS = 500
#: Debounce перезапроса приоров после probe_cycle (мс)
PRIORS_DEBOUNCE_MS = 800

_MONO = "Consolas"


def _mono_font(point_size: int = 9) -> QFont:
    """Монолитный шрифт для моно-ячеек таблиц (контракт: задавать явно)."""
    font = QFont(_MONO)
    font.setPointSize(point_size)
    return font


# ---------------- форматирование (1:1 с probes.js) ----------------


def _num(value: Any) -> float | None:
    """JS Number(): не-число/NaN → None."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _fmt_ts(ts: Any) -> str:
    """epoch (сек или мс) → HH:MM:SS; пусто/ноль → «—»."""
    n = _num(ts)
    if n is None or n <= 0:
        return "—"
    if n > 1e12:  # мс → с
        n = n / 1000.0
    return datetime.fromtimestamp(n).strftime("%H:%M:%S")


def _fmt_ts_full(ts: Any) -> str:
    """epoch → DD.MM HH:MM:SS."""
    n = _num(ts)
    if n is None or n <= 0:
        return "—"
    if n > 1e12:
        n = n / 1000.0
    return datetime.fromtimestamp(n).strftime("%d.%m %H:%M:%S")


def _fmt_score(score: Any) -> str:
    """score 0..1 (или уже проценты) → «83%»."""
    s = _num(score)
    if s is None:
        return "—"
    pct = s * 100 if s <= 1 else s
    return f"{round(pct)}%"


def _data_of(payload: Any) -> Any:
    """dataOf(): ответ может быть обёрнут {ok, data} — достаём data."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _extract_results(data: Any) -> list[dict[str, Any]]:
    """Запасные формы ответа /api/probes/results: массив | {results} | {items}."""
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("results"), list):
            return [row for row in data["results"] if isinstance(row, dict)]
        if isinstance(data.get("items"), list):
            return [row for row in data["items"] if isinstance(row, dict)]
    return []


def _extract_parked(data: Any) -> list[dict[str, Any]]:
    """extractParked(): {active:{target: entry}, expired:{...}} → плоский список.

    Бэкенд отдаёт {active, expired} — склеиваем обе части, помечая истёкшие.
    Запасные формы: массив, {items}, либо плоский {target: entry}.
    """
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("items"), list):
        return [row for row in data["items"] if isinstance(row, dict)]
    if data.get("active") is not None or data.get("expired") is not None:
        rows: list[dict[str, Any]] = []
        for part, expired in (("active", False), ("expired", True)):
            bucket = data.get(part)
            if not isinstance(bucket, dict):
                continue
            for target, value in bucket.items():
                row = {"target": target, "expired": expired}
                if isinstance(value, dict):
                    row.update(value)
                rows.append(row)
        return rows
    rows = []
    for target, value in data.items():
        row: dict[str, Any] = {"target": target}
        if isinstance(value, dict):
            row.update(value)
        rows.append(row)
    return rows


def _extract_prior_rows(data: Any) -> list[dict[str, Any]]:
    """extractPriorRows(): группы приоров → строки {group, askey, strat, score}.

    ``groups`` может быть объектом ``{group: {askey: {strat: [ok, fail]}}}`` —
    тогда лучшая стратегия выбирается по posterior (ok+beta)/(ok+fail+2*beta),
    либо уже массивом топ-строк. Сортировка по score по убыванию.
    """
    groups = data.get("groups") if isinstance(data, dict) else None
    rows: list[dict[str, Any]] = []
    if isinstance(groups, list):
        for g in groups:
            if not isinstance(g, dict):
                continue
            rows.append(
                {
                    "group": str(g.get("group", g.get("name", "?"))),
                    "askey": str(g.get("askey", "?")),
                    "strat": str(g.get("strat", g.get("strategy", "—"))),
                    "score": g.get("score"),
                }
            )
    elif isinstance(groups, dict):
        for group, askeys in groups.items():
            if not isinstance(askeys, dict):
                continue
            for askey, strats in askeys.items():
                best: str | None = None
                best_score = -1.0
                if isinstance(strats, dict):
                    for strat, cnt in strats.items():
                        if isinstance(cnt, (list, tuple)) and len(cnt) >= 2:
                            ok = _num(cnt[0]) or 0.0
                            fail = _num(cnt[1]) or 0.0
                        elif isinstance(cnt, dict):
                            ok = _num(cnt.get("ok")) or 0.0
                            fail = _num(cnt.get("fail")) or 0.0
                        else:
                            ok = fail = 0.0
                        score = (ok + BETA_PRIOR) / (ok + fail + 2 * BETA_PRIOR)
                        if score > best_score:
                            best_score = score
                            best = str(strat)
                if best is not None:
                    rows.append(
                        {"group": str(group), "askey": str(askey), "strat": best, "score": best_score}
                    )
    rows.sort(key=lambda r: _num(r.get("score")) or 0.0, reverse=True)
    return rows


def _confirm(parent: QWidget | None, title: str, text: str, ok_label: str) -> bool:
    """confirmModal(): деструктивные действия — QMessageBox.question.

    Отдельная функция уровня модуля — тесты подменяют ответ детерминированно,
    не гоняя настоящий exec().
    """
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    ok_btn = box.addButton(ok_label, QMessageBox.ButtonRole.YesRole)
    box.addButton("Отмена", QMessageBox.ButtonRole.NoRole)
    box.setIcon(QMessageBox.Icon.Question)
    box.exec()
    return box.clickedButton() is ok_btn


class ProbesPage(QWidget):
    """Страница «Пробы»: статус, результаты, сетевой профиль, приоры, парковка."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge
        self._call_service = call_service
        # История показанных тостов/ошибок: диагностика (не прореживаем) и
        # удобные проверки в тестах: [(kind, text), ...].
        self._status_history: list[tuple[str, str]] = []
        self._build_ui()
        self._connect_bridge()
        # Первый показ данных — сразу при создании страницы (как router → reloadProbes).
        self._reload_all()

    # ==================== UI ====================

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # Инлайн-зона статуса: тосты и ошибки (аналог toast-контейнера веба).
        self._status_label = QLabel("")
        self._status_label.setObjectName("status-zone")
        self._status_label.setWordWrap(True)
        self._status_label.setProperty("kind", "empty")
        root.addWidget(self._status_label)
        # Автоочистка тоста по ttl (как setTimeout в toast.js).
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self._notify("", "empty", ttl_ms=0))
        # Debounce-таймеры живых обновлений (как debounce() в probes.js).
        self._results_debounce = QTimer(self)
        self._results_debounce.setSingleShot(True)
        self._results_debounce.setInterval(RESULTS_DEBOUNCE_MS)
        self._results_debounce.timeout.connect(self._reload_results)
        self._priors_debounce = QTimer(self)
        self._priors_debounce.setSingleShot(True)
        self._priors_debounce.setInterval(PRIORS_DEBOUNCE_MS)
        self._priors_debounce.timeout.connect(self._reload_priors)

        # Страница длинная — скролл, как section.page в вебе.
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        title = QLabel("Пробы")
        title.setObjectName("page-title")
        content_layout.addWidget(title)
        desc = QLabel(
            "Активные пробы целей: baseline — в обход движка (с локальных портов, которые движок не видит), "
            "verified — через движок на залоченной стратегии. Сравнение режимов показывает, виноваты ли "
            "стратегия/лок или цель реально недоступна."
        )
        desc.setObjectName("page-desc")
        desc.setWordWrap(True)
        content_layout.addWidget(desc)

        # ---------- карточка «Статус проб» ----------
        card, card_l, _title = self._make_card("Статус проб")
        content_layout.addWidget(card)
        self._diag_label = QLabel("⏸ —")
        self._diag_label.setObjectName("status-diagnosis")
        self._diag_label.setProperty("state", "idle")
        self._diag_label.setWordWrap(True)
        card_l.addWidget(self._diag_label)
        self._meta_label = QLabel("")
        self._meta_label.setObjectName("status-meta")
        self._meta_label.setWordWrap(True)
        card_l.addWidget(self._meta_label)

        # ---------- карточка «Результаты проб» ----------
        card, card_l, count = self._make_card("Результаты проб")
        content_layout.addWidget(card)
        self._results_count = count

        toolbar = QHBoxLayout()
        self._mode_filter = QComboBox()
        self._mode_filter.addItem("Все режимы", "")
        self._mode_filter.addItem("baseline", "baseline")
        self._mode_filter.addItem("verified", "verified")
        self._mode_filter.setObjectName("probes-mode-filter")
        self._mode_filter.currentIndexChanged.connect(self._reload_results)  # «change» в вебе
        toolbar.addWidget(self._mode_filter)
        reload_btn = QPushButton("↻")
        reload_btn.setToolTip("Обновить")
        reload_btn.setObjectName("probes-reload")
        reload_btn.clicked.connect(self._reload_all)
        toolbar.addWidget(reload_btn)
        self._run_btn = QPushButton("▶ Запустить цикл")
        self._run_btn.setObjectName("probes-run")
        self._run_btn.clicked.connect(self._run_cycle)
        toolbar.addWidget(self._run_btn)
        toolbar.addStretch(1)
        card_l.addLayout(toolbar)

        # Форма ручной проверки цели (#probe-check-form).
        check_row = QHBoxLayout()
        self._check_input = QLineEdit()
        self._check_input.setPlaceholderText("Ручная проверка цели (например: youtube.com)")
        self._check_input.returnPressed.connect(self._manual_check)
        check_row.addWidget(self._check_input, 1)
        self._check_mode = QComboBox()
        self._check_mode.addItem("baseline", "baseline")
        self._check_mode.addItem("verified", "verified")
        check_row.addWidget(self._check_mode)
        self._check_btn = QPushButton("⚡ Проверить")
        self._check_btn.setToolTip("POST /api/probes/check")
        self._check_btn.clicked.connect(self._manual_check)
        check_row.addWidget(self._check_btn)
        card_l.addLayout(check_row)

        self._results_table = self._make_table(
            ["Время", "Цель", "Режим", "OK", "RTT, мс", "Стратегия", "Деталь", "?"],
            "probes-table",
        )
        self._results_table.horizontalHeader().setSectionResizeMode(
            7, QHeaderView.ResizeMode.ResizeToContents
        )
        card_l.addWidget(self._results_table)
        self._results_empty = self._make_empty_note("Нет результатов проб", card_l)
        # loading-note веба: строка «Загрузка результатов…» внутри карточки.
        self._loading_label = QLabel("")
        self._loading_label.setObjectName("loading-note")
        self._loading_label.hide()
        card_l.addWidget(self._loading_label)

        # ---------- карточка «Сетевой профиль» ----------
        card, card_l, _title = self._make_card("Сетевой профиль")
        content_layout.addWidget(card)
        profile_row = QHBoxLayout()
        key = QLabel("Текущий профиль:")
        key.setObjectName("kv-key")
        profile_row.addWidget(key)
        self._net_profile_label = QLabel("—")
        self._net_profile_label.setObjectName("net-profile")
        self._net_profile_label.setFont(_mono_font())
        profile_row.addWidget(self._net_profile_label)
        profile_row.addStretch(1)
        card_l.addLayout(profile_row)
        detect_row = QHBoxLayout()
        self._detect_btn = QPushButton("🌐 Определить")
        self._detect_btn.setObjectName("probes-detect-net")
        self._detect_btn.clicked.connect(self._detect_network)
        detect_row.addWidget(self._detect_btn)
        detect_row.addStretch(1)
        card_l.addLayout(detect_row)
        hint = QLabel(
            "Профиль определяется по публичному IP (группа IP-диапазонов) и используется для выбора приоров."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        card_l.addWidget(hint)

        # ---------- карточка «Приоры (топ групп)» ----------
        card, card_l, count = self._make_card("Приоры (топ групп)")
        content_layout.addWidget(card)
        self._priors_count = count
        self._priors_table = self._make_table(["Группа", "AS", "Лучшая стратегия", "Score"], "priors-table")
        card_l.addWidget(self._priors_table)
        self._priors_empty = self._make_empty_note(
            "Приоры пока пусты — появятся после первых проб и соединений", card_l
        )
        reset_row = QHBoxLayout()
        self._reset_btn = QPushButton("🗑 Сбросить приоры")
        self._reset_btn.setObjectName("btn-danger-ghost")
        self._reset_btn.clicked.connect(self._reset_priors)
        reset_row.addWidget(self._reset_btn)
        reset_row.addStretch(1)
        card_l.addLayout(reset_row)

        # ---------- карточка «Запаркованные цели» ----------
        card, card_l, count = self._make_card("Запаркованные цели")
        content_layout.addWidget(card)
        self._parked_count = count
        self._parked_table = self._make_table(["Цель", "AS", "Fails", "Развенчание", ""], "parked-table")
        card_l.addWidget(self._parked_table)
        self._parked_empty = self._make_empty_note("Нет запаркованных целей", card_l)

        content_layout.addStretch(1)

    def _make_card(self, title: str) -> tuple[QFrame, QVBoxLayout, QLabel]:
        """div.card с .card-title (+ правая метка-счётчик в .card-title-row).

        Стили приходят из theme.qss по objectName; здесь — только структура.
        """
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)
        title_row = QHBoxLayout()
        label = QLabel(title)
        label.setObjectName("card-title")
        title_row.addWidget(label)
        title_row.addStretch(1)
        right = QLabel("")
        right.setObjectName("card-title-right")
        title_row.addWidget(right)
        layout.addLayout(title_row)
        return card, layout, right

    def _make_table(self, headers: list[str], object_name: str) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setObjectName(object_name)
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().hide()
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        return table

    def _make_empty_note(self, text: str, parent_layout: QVBoxLayout) -> QLabel:
        note = QLabel(text)
        note.setObjectName("empty-note")
        note.hide()
        parent_layout.addWidget(note)
        return note

    # ==================== уведомления (тосты/ошибки) ====================

    def _notify(self, text: str, kind: str = "info", ttl_ms: int = 5000) -> None:
        """Тост веба → инлайн-зона статуса. kind: info|success|error|empty."""
        self._status_history.append((kind, text))
        log(f"тост[{kind}]: {text}", "INFO", component="qtui.probes")
        self._status_label.setText(text)
        self._status_label.setProperty("kind", kind)
        # repolish: theme.qss подхватывает селектор по [kind="..."].
        self._status_label.style().unpolish(self._status_label)
        self._status_label.style().polish(self._status_label)
        if ttl_ms > 0:
            self._status_timer.start(ttl_ms)
        else:
            self._status_timer.stop()

    def _notify_error(self, message: str) -> None:
        """toastError(): в зону статуса — сообщение исключения, в лог — целиком.

        on_error приходит со строкой с traceback: последняя непустая строка —
        это «ExceptionType: message», аналог err.message в вебе.
        """
        log(f"ошибка API: {message}", "ERROR", component="qtui.probes")
        lines = [line for line in (message or "").strip().splitlines() if line.strip()]
        short = lines[-1][:300] if lines else "Неизвестная ошибка"
        self._notify(short, "error")

    def _set_loading(self, on: bool, text: str = "Загрузка…") -> None:
        """setLoading(): loading-note внутри карточки результатов."""
        self._loading_label.setText(text)
        self._loading_label.setVisible(on)

    def last_status(self) -> tuple[str, str] | None:
        """Последний показанный тост (kind, text) — для тестов и диагностики."""
        return self._status_history[-1] if self._status_history else None

    # ==================== bridge: живые обновления ====================

    def _connect_bridge(self) -> None:
        # payload пришёл, но содержимое не важно: как SSE-подписки в probes.js,
        # сигнал лишь триггерит перезапрос данных.
        self._bridge.probe_result.connect(self._on_probe_result)
        self._bridge.probe_cycle.connect(self._on_probe_cycle)
        self._bridge.direct_ok.connect(self._on_direct_ok)

    def _on_probe_result(self, _payload: dict) -> None:
        log("probe_result: планируем перезапрос результатов", "DEBUG", component="qtui.probes")
        self._results_debounce.start()  # debounce(500)

    def _on_probe_cycle(self, _payload: dict) -> None:
        log("probe_cycle: статус + перезапрос результатов и приоров", "DEBUG", component="qtui.probes")
        self._reload_status()
        self._results_debounce.start()  # debounce(500)
        self._priors_debounce.start()  # debounce(800)

    def _on_direct_ok(self, _payload: dict) -> None:
        log("direct_ok: перезапрос статуса проб", "DEBUG", component="qtui.probes")
        self._reload_status()

    # ==================== загрузка данных ====================

    def _reload_all(self) -> None:
        """reloadAll(): статус + результаты + приоры + запаркованные."""
        self._reload_status()
        self._reload_results()
        self._reload_priors()
        self._reload_parked()

    def _reload_status(self) -> None:
        svc = get_service()
        self._call_service(
            lambda: svc.probes_status(),
            lambda data: self._render_status(_data_of(data)),
            self._notify_error,
        )

    def _reload_results(self) -> None:
        svc = get_service()
        mode = self._mode_filter.currentData() or ""
        self._set_loading(True, "Загрузка результатов…")

        def on_done(data: Any) -> None:
            self._render_results(_extract_results(_data_of(data)))
            self._set_loading(False)

        def on_error(message: str) -> None:
            self._notify_error(message)
            self._set_loading(False)

        self._call_service(lambda: svc.probes_results(RESULTS_LIMIT, mode), on_done, on_error)

    def _reload_priors(self) -> None:
        svc = get_service()
        self._call_service(
            lambda: svc.priors_get(),
            lambda data: self._render_priors(_data_of(data)),
            self._notify_error,
        )

    def _reload_parked(self) -> None:
        svc = get_service()
        self._call_service(
            lambda: svc.parked_list(),
            lambda data: self._render_parked(_extract_parked(_data_of(data))),
            self._notify_error,
        )

    # ==================== рендер ====================

    def _render_status(self, st: Any) -> None:
        """renderStatus(): диагностическая строка + мета-строка статуса проб."""
        st = st if isinstance(st, dict) else {}
        enabled = bool(st.get("enabled"))
        running = bool(st.get("running"))
        if not enabled:
            state, ico, text = "idle", "⏸", "Пробы выключены (probes.enabled = false)"
        elif running:
            state, ico, text = "running", "▶", "Пробы включены и выполняются по расписанию"
        else:
            state, ico, text = "learning", "⏸", "Пробы включены, но цикл не запущен (сервис остановлен?)"
        self._diag_label.setText(f"{ico} {text}")
        self._diag_label.setProperty("state", state)
        self._diag_label.style().unpolish(self._diag_label)
        self._diag_label.style().polish(self._diag_label)

        # Целей: массив → длина; число → как есть; нет → «—».
        raw_targets = st.get("targets_probed", st.get("targets"))
        targets = len(raw_targets) if isinstance(raw_targets, (list, tuple)) else raw_targets
        meta = [
            f"последний цикл: {_fmt_ts_full(st.get('last_cycle'))}",
            f"целей: {targets if targets is not None else '—'}",
            f"сетевой профиль: {st.get('network_profile') or '—'}",
        ]
        # direct_ok_count бэк отдаёт опционально; если поля нет — не показываем.
        direct_ok = _num(st.get("direct_ok_count"))
        if direct_ok is not None:
            meta.append(f"direct-ok: {int(direct_ok)}")
        self._meta_label.setText(" · ".join(meta))

        if st.get("network_profile"):
            self._net_profile_label.setText(str(st["network_profile"]))

    def _render_results(self, rows: list[dict[str, Any]]) -> None:
        """renderResults(): таблица результатов проб (новые сверху — бэк сортирует)."""
        self._results_table.setRowCount(0)
        self._results_empty.setVisible(not rows)
        self._results_count.setText(f"{len(rows)} строк" if rows else "")
        for r in rows:
            ok = bool(r.get("ok"))
            target = str(r.get("target") or "")
            mode = str(r.get("mode") or "baseline")
            row = self._results_table.rowCount()
            self._results_table.insertRow(row)

            self._set_mono_item(self._results_table, row, 0, _fmt_ts(r.get("ts")))
            self._set_mono_item(self._results_table, row, 1, target or "?")

            # Тег режима: span.tag.baseline|verified → QLabel со свойством mode.
            mode_tag = QLabel(mode)
            mode_tag.setObjectName("tag")
            mode_tag.setProperty("mode", mode)
            self._results_table.setCellWidget(row, 2, mode_tag)

            verdict = QLabel("✓" if ok else "✗")
            verdict.setObjectName("cell-verdict")
            verdict.setProperty("ok", ok)
            self._results_table.setCellWidget(row, 3, verdict)

            rtt = r.get("rtt_ms")
            self._set_mono_item(
                self._results_table, row, 4, str(rtt) if rtt is not None else "—", align_right=True
            )
            strategy = r.get("strategy")
            self._set_mono_item(
                self._results_table, row, 5, str(strategy) if strategy is not None else "—", align_right=True
            )

            detail = QTableWidgetItem(str(r.get("detail") or ""))
            detail.setForeground(self.palette().placeholderText())  # cell-muted
            self._results_table.setItem(row, 6, detail)

            recheck = QPushButton("⚡")
            recheck.setObjectName("btn-ghost")
            recheck.setToolTip(f"Повторная проверка: {target} ({mode})")
            recheck.clicked.connect(lambda _checked=False, t=target, m=mode: self._check_target(t, m))
            self._results_table.setCellWidget(row, 7, recheck)

    @staticmethod
    def _set_mono_item(
        table: QTableWidget, row: int, col: int, text: str, align_right: bool = False
    ) -> None:
        item = QTableWidgetItem(text)
        item.setFont(_mono_font())
        if align_right:
            item.setTextAlignment(Qt.AlignmentFlag.AlignRight)
        table.setItem(row, col, item)

    def _render_priors(self, data: Any) -> None:
        """renderPriors(): топ групп приоров + сетевой профиль из ответа."""
        data = data if isinstance(data, dict) else {}
        if data.get("network_profile"):
            self._net_profile_label.setText(str(data["network_profile"]))
        rows = _extract_prior_rows(data)[:PRIORS_TOP]
        self._priors_table.setRowCount(0)
        self._priors_empty.setVisible(not rows)
        self._priors_count.setText(f"топ {len(rows)}" if rows else "")
        for r in rows:
            row = self._priors_table.rowCount()
            self._priors_table.insertRow(row)
            self._set_mono_item(self._priors_table, row, 0, str(r.get("group")))
            askey = QLabel(str(r.get("askey") or "").upper())
            askey.setObjectName("tag")
            self._priors_table.setCellWidget(row, 1, askey)
            self._set_mono_item(self._priors_table, row, 2, str(r.get("strat")), align_right=True)
            self._set_mono_item(self._priors_table, row, 3, _fmt_score(r.get("score")), align_right=True)

    def _render_parked(self, items: list[dict[str, Any]]) -> None:
        """renderParked(): запаркованные цели + кнопки ручного развенчания."""
        self._parked_table.setRowCount(0)
        self._parked_empty.setVisible(not items)
        self._parked_count.setText(f"{len(items)} шт." if items else "")
        for it in items:
            row = self._parked_table.rowCount()
            self._parked_table.insertRow(row)
            self._set_mono_item(self._parked_table, row, 0, str(it.get("target", "?")))
            askey = QLabel(str(it.get("askey") or "?").upper())
            askey.setObjectName("tag")
            self._parked_table.setCellWidget(row, 1, askey)
            fails = it.get("fails")
            self._set_mono_item(
                self._parked_table, row, 2, str(fails) if fails is not None else "—", align_right=True
            )
            self._set_mono_item(self._parked_table, row, 3, _fmt_ts_full(it.get("until")))
            unpark = QPushButton("Unpark")
            unpark.setObjectName("btn-ghost")
            unpark.setToolTip("Развенчать цель досрочно")
            unpark.clicked.connect(
                lambda _checked=False, t=str(it.get("target", "")): self._unpark(t)
            )
            self._parked_table.setCellWidget(row, 4, unpark)

    # ==================== действия ====================

    def _run_cycle(self) -> None:
        """«▶ Запустить цикл»: POST /api/probes/run (синхронный, может идти долго).

        Кнопка блокируется до прихода on_done/on_error — как disabled в вебе.
        """
        self._run_btn.setEnabled(False)
        self._run_btn.setText("⏳ Цикл…")
        svc = get_service()

        def restore() -> None:
            self._run_btn.setEnabled(True)
            self._run_btn.setText("▶ Запустить цикл")

        def on_done(data: Any) -> None:
            d = _data_of(data)
            ran = ""
            if isinstance(d, dict) and d.get("n") is not None:
                ran = f", целей: {d['n']}"
            self._notify(f"Цикл проб выполнен{ran}", "success", 4000)
            self._reload_all()
            restore()

        def on_error(message: str) -> None:
            self._notify_error(message)
            restore()

        self._call_service(lambda: svc.probes_run(), on_done, on_error)

    def _detect_network(self) -> None:
        """«🌐 Определить»: POST /api/priors/detect_network → обновить профиль."""
        self._detect_btn.setEnabled(False)
        svc = get_service()

        def restore() -> None:
            self._detect_btn.setEnabled(True)

        def on_done(data: Any) -> None:
            d = _data_of(data)
            profile = d.get("network_profile", d.get("profile")) if isinstance(d, dict) else None
            if profile:
                self._net_profile_label.setText(str(profile))
            self._notify(f"Сетевой профиль: {profile or 'определён'}", "success", 4000)
            self._reload_status()
            self._reload_priors()
            restore()

        def on_error(message: str) -> None:
            self._notify_error(message)
            restore()

        self._call_service(lambda: svc.priors_detect_network(), on_done, on_error)

    def _reset_priors(self) -> None:
        """«🗑 Сбросить приоры»: подтверждение (деструктивное) → POST /api/priors/reset."""
        ok = _confirm(
            self,
            "Сбросить приоры?",
            "Все накопленные приоры (группы, score стратегий, сетевой профиль) будут удалены. "
            "Порядок перебора стратегий вернётся к исходному.",
            "🗑 Сбросить",
        )
        if not ok:
            return
        svc = get_service()

        def on_done(_data: Any) -> None:
            self._notify("Приоры сброшены", "success", 3500)
            self._reload_status()
            self._reload_priors()

        self._call_service(lambda: svc.priors_reset(), on_done, self._notify_error)

    def _unpark(self, target: str) -> None:
        """Unpark в строке таблицы: POST /api/parked/unpark {target}."""
        svc = get_service()

        def on_done(_data: Any) -> None:
            self._notify(f"{target} развенчан", "success", 3500)
            self._reload_parked()

        self._call_service(
            lambda: svc.parked_unpark({"target": target}), on_done, self._notify_error
        )

    # ==================== ручная проверка (POST /api/probes/check) ====================

    def _toast_probe_result(self, target: str, mode: str, result: Any) -> None:
        """toastProbeResult(): тост по результату ручной/повторной проверки."""
        result = result if isinstance(result, dict) else None
        ok = bool(result and result.get("ok"))
        rtt = ""
        if result and result.get("rtt_ms") is not None:
            rtt = f", rtt {result['rtt_ms']} мс"
        detail = f" — {result['detail']}" if result and result.get("detail") else ""
        if ok:
            self._notify(f"⚡ {target} ({mode}): OK{rtt}", "success", 5000)
        else:
            self._notify(f"⚡ {target} ({mode}): FAIL{detail}", "error", 7000)

    def _check_target(self, target: str, mode: str) -> None:
        """checkTarget(): ручная/повторная проба → тост → перезагрузка результатов и статуса.

        Проверка может идти до минуты — блокируем кнопку, пока идёт op.
        """
        target = str(target or "").strip()
        if not target:
            self._notify("Укажите цель для проверки", "error")
            return
        mode = "verified" if mode == "verified" else "baseline"
        self._check_btn.setEnabled(False)
        svc = get_service()

        def restore() -> None:
            self._check_btn.setEnabled(True)

        def on_done(data: Any) -> None:
            # probeResultOf(): {result} | {data:{result}} | сам объект результата.
            payload = _data_of(data)
            result = payload.get("result") if isinstance(payload, dict) else None
            if result is None and isinstance(payload, dict) and ("ok" in payload or "detail" in payload):
                result = payload
            self._toast_probe_result(target, mode, result)
            self._reload_results()
            self._reload_status()
            restore()

        def on_error(message: str) -> None:
            self._notify_error(message)
            restore()

        self._call_service(lambda: svc.probes_check(target, mode), on_done, on_error)

    def _manual_check(self) -> None:
        """Кнопка «⚡ Проверить» формы ручной проверки (поля input + mode)."""
        self._check_target(self._check_input.text(), self._check_mode.currentData() or "baseline")


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка входа страницы для реестра orch.qtui.pages (контракт стыка)."""
    return ProbesPage(bridge, call_service)
