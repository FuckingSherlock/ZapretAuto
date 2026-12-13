# -*- coding: utf-8 -*-
"""Страница «Блокировки» — Qt-перенос js/pages/blocked.js (+ блок #page-blocked).

Запрещённые стратегии по доменам: GET /api/blocked (svc.blocked_list),
запрет стратегии (POST /api/blocked → svc.block_strategy) и снятие запрета
(DELETE /api/blocked → svc.unblock_strategy). Мутации рестартуют движок на
бэке — подтверждение с RESTART_WARNING (паритет confirmModal).

Свёрнутая строка домена + диапазоны стратегий; раскрытие — чипы стратегий
(аналог row-detail + chip из js). Раскрытые домены переживают перерендер
(фильтр, снятие запрета) — множество expanded живёт на странице.

Контракт стыка: create_page(bridge, call_service) -> QWidget; все обращения
к сервису — только через call_service (op в воркере, колбэки в UI-потоке).
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from orch.service.commands import get_service  # только для построения op-callable

# Предупреждение для операций, рестартящих движок (паритет js/modal.js).
RESTART_WARNING = (
    "Движок будет перезапущен. UDP-локи (голос) сбросятся — нужен перезаход в канал."
)

_COL_TOGGLE, _COL_DOMAIN, _COL_RANGES, _COL_TYPE = range(4)
_HEADERS = ["", "Домен", "Запрещённые стратегии", "Тип"]


def _confirm(parent: QWidget | None, title: str, text: str, ok_text: str) -> bool:
    """Модальное подтверждение (аналог confirmModal). Отдельная функция модуля —
    чтобы тесты подменяли её monkeypatch-ем (offscreen exec блокирует цикл)."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    ok = box.addButton(ok_text, QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
    box.exec()
    return box.clickedButton() is ok


def _data_of(payload: Any) -> Any:
    """{ok, data} → data (паритет dataOf): сервис отдаёт данные напрямую."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _mono() -> QFont:
    """Монолитный шрифт для домена/диапазонов (аналог .mono-cell)."""
    return QFont("Consolas")


def _first_line(text: str) -> str:
    """on_error приходит с traceback — для инлайн-зоны берём первую строку."""
    return (text or "").strip().splitlines()[0] if (text or "").strip() else "неизвестная ошибка"


def compact_ranges(nums: list[int]) -> list[str]:
    """[0,1,2,97] → ["0–2", "97"] — компактные числовые диапазоны.

    Прямой порт compactRanges из js/pages/blocked.js (экспортирована там для тестов).
    """
    unique = sorted({int(n) for n in nums if isinstance(n, (int, float))})
    parts: list[str] = []
    i = 0
    while i < len(unique):
        j = i
        while j + 1 < len(unique) and unique[j + 1] == unique[j] + 1:
            j += 1
        parts.append(str(unique[i]) if i == j else f"{unique[i]}–{unique[j]}")
        i = j + 1
    return parts


def _make_table(headers: list[str]) -> QTableWidget:
    """Read-only таблица (аналог <table class="table">)."""
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.horizontalHeader().setStretchLastSection(True)
    return table


class _BlockedPage(QWidget):
    """Страница «Блокировки»: список заблокированных + ручной запрет/снятие."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge  # duck typing: сигналы bridge (здесь не читаются)
        self._call = call_service
        self._busy = False
        # Домены с раскрытой detail-строкой (переживает перерендер, паритет js).
        self._expanded: set[str] = set()

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        title = QLabel("Блокировки")
        title_font = QFont()
        title_font.setPointSize(14)
        title_font.setBold(True)
        title.setFont(title_font)
        root.addWidget(title)

        desc = QLabel(
            "Запрещённые стратегии по доменам: оркестратор не будет их выбирать."
        )
        desc.setWordWrap(True)
        root.addWidget(desc)

        # ---- Карточка «Список» ----
        list_card = QGroupBox()
        list_card.setObjectName("blocked-list-card")
        card_layout = QVBoxLayout(list_card)

        toolbar = QHBoxLayout()
        self._filter = QLineEdit()
        self._filter.setObjectName("blocked-filter")
        self._filter.setPlaceholderText("Фильтр по домену…")
        self._filter.setClearButtonEnabled(True)
        toolbar.addWidget(self._filter, stretch=1)

        self._reload_btn = QPushButton("↻")
        self._reload_btn.setObjectName("blocked-reload")
        self._reload_btn.setToolTip("Обновить")
        toolbar.addWidget(self._reload_btn)
        card_layout.addLayout(toolbar)

        self._counts = QLabel("")
        self._counts.setObjectName("blocked-counts")
        card_layout.addWidget(self._counts)

        self._table = _make_table(_HEADERS)
        self._table.setObjectName("blocked-table")
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_DOMAIN, QHeaderView.ResizeMode.Stretch
        )
        card_layout.addWidget(self._table, stretch=1)
        root.addWidget(list_card, stretch=1)

        # ---- Карточка «Запретить стратегию» ----
        manual_card = QGroupBox("Запретить стратегию")
        manual_card.setObjectName("blocked-manual-card")
        manual_layout = QVBoxLayout(manual_card)

        form = QHBoxLayout()
        self._new_domain = QLineEdit()
        self._new_domain.setObjectName("blocked-new-domain")
        self._new_domain.setPlaceholderText("Домен (например: youtube.com)")
        form.addWidget(self._new_domain, stretch=1)

        self._new_strategy = QLineEdit()
        self._new_strategy.setObjectName("blocked-new-strategy")
        self._new_strategy.setPlaceholderText("№ стратегии")
        self._new_strategy.setMaximumWidth(120)
        form.addWidget(self._new_strategy)

        self._apply_btn = QPushButton("⛔ Запретить")
        self._apply_btn.setObjectName("blocked-new-apply")
        form.addWidget(self._apply_btn)
        manual_layout.addLayout(form)
        root.addWidget(manual_card)

        # ---- Инлайн-зона статуса (замена toast-контейнеру) ----
        self._status = QLabel("")
        self._status.setObjectName("blocked-status")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        self._busy_buttons = [self._reload_btn, self._apply_btn]

        # Дебаунс фильтра (паритет debounce(reload, 350)).
        self._filter_timer = self._make_debounce_timer()
        self._filter.textChanged.connect(lambda _text: self._filter_timer.start())
        self._reload_btn.clicked.connect(lambda: self._reload())
        self._apply_btn.clicked.connect(lambda: self._block_manual())

        self._reload()

    def _make_debounce_timer(self):
        """QTimer(singleShot, 350 мс) → reload (общий для фильтра)."""
        from PySide6.QtCore import QTimer

        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(350)
        timer.timeout.connect(self._reload)
        return timer

    # ---------------- service-обращения (только через call_service) ----------------

    def _reload(self) -> None:
        """GET /api/blocked?filter= → {items: [{domain, strategies, user_done}], counts}."""
        if self._busy:
            return
        self._set_busy(True)
        filter_text = self._filter.text().strip()
        self._call(
            lambda: get_service().blocked_list(filter_text=filter_text),
            self._on_loaded,
            self._on_error,
        )

    def _block_manual(self) -> None:
        """POST /api/blocked {domain, strategy} — запрет стратегии (+рестарт если шёл)."""
        domain = self._new_domain.text().strip()
        raw_strategy = self._new_strategy.text().strip()
        if not domain:
            self._status.setText("Укажите домен")
            return
        try:
            strategy = int(raw_strategy)
        except ValueError:
            strategy = -1
        if strategy < 0:
            self._status.setText("Укажите номер стратегии (неотрицательный)")
            return
        ok = _confirm(
            self,
            "Запретить стратегию?",
            f"{RESTART_WARNING}\n\nЗапретить стратегию {strategy} для {domain}?",
            "⛔ Запретить",
        )
        if not ok:
            return
        self._set_busy(True)
        self._call(
            lambda: get_service().block_strategy({"domain": domain, "strategy": strategy}),
            lambda _result: self._on_mutated(
                f"Стратегия {strategy} запрещена для {domain}", clear_inputs=True
            ),
            self._on_error,
        )

    def _unblock(self, domain: str, strategy: int) -> None:
        """DELETE /api/blocked {domain, strategy} — снять запрет (+рестарт если шёл)."""
        ok = _confirm(
            self,
            "Снять запрет стратегии?",
            f"{RESTART_WARNING}\n\nСнять запрет стратегии {strategy} для {domain}?",
            "Разрешить",
        )
        if not ok:
            return
        self._set_busy(True)
        self._call(
            lambda: get_service().unblock_strategy(
                {"domain": domain, "strategy": strategy}
            ),
            lambda _result: self._on_mutated(f"Стратегия {strategy} разрешена для {domain}"),
            self._on_error,
        )

    # ---------------- колбэки call_service (UI-поток) ----------------

    def _on_loaded(self, payload: Any) -> None:
        """Рендер ответа blocked_list: counts-строка + таблица с detail-строками."""
        data = _data_of(payload) or {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        counts = data.get("counts") if isinstance(data.get("counts"), dict) else None
        if counts:
            total = counts.get("total", counts.get("all"))
            if total is None:
                total = len(counts)
            self._counts.setText(f"Доменов с блокировками: {total} · показано: {len(items)}")
        else:
            self._counts.setText(f"Доменов с блокировками: {len(items)}")
        self._render_items(items)
        self._set_busy(False)

    def _on_mutated(self, message: str, clear_inputs: bool = False) -> None:
        """Успешная мутация: тост-статус → очистка полей → перечитывание списка."""
        self._status.setText(message)
        if clear_inputs:
            self._new_domain.clear()
            self._new_strategy.clear()
        self._set_busy(False)
        self._reload()

    def _on_error(self, text: str) -> None:
        """on_error(str с traceback) → инлайн-зона статуса; контролы разблокируются."""
        self._status.setText("⚠ " + _first_line(text))
        self._set_busy(False)

    # ---------------- рендер ----------------

    def _render_items(self, items: list[dict[str, Any]]) -> None:
        self._table.setRowCount(0)
        if not items:
            self._table.insertRow(0)
            note = QTableWidgetItem("Нет блокировок")
            note.setFlags(Qt.ItemFlag.NoItemFlags)
            self._table.setItem(0, 0, note)
            self._table.setSpan(0, 0, 1, len(_HEADERS))
            return
        for item in items:
            domain = str(item.get("domain") or "")
            strategies = [
                int(s) for s in (item.get("strategies") or []) if isinstance(s, (int, float))
            ]
            ranges = ", ".join(compact_ranges(strategies))
            open_ = domain in self._expanded and strategies

            main_row = self._table.rowCount()
            self._table.insertRow(main_row)

            if strategies:
                toggle_btn = QPushButton("▾" if open_ else "▸")
                toggle_btn.setToolTip("Показать / скрыть стратегии")
                toggle_btn.clicked.connect(
                    lambda _checked=False, d=domain: self._toggle_detail(d)
                )
                self._table.setCellWidget(main_row, _COL_TOGGLE, toggle_btn)
            else:
                muted = QTableWidgetItem("—")
                muted.setFlags(Qt.ItemFlag.NoItemFlags)
                self._table.setItem(main_row, _COL_TOGGLE, muted)

            domain_cell = QTableWidgetItem(domain)
            domain_cell.setFont(_mono())
            # count-badge: сколько стратегий у домена (title с диапазонами в js).
            domain_cell.setToolTip(f"Стратегий: {len(strategies)} · {ranges}" if ranges else "")
            self._table.setItem(main_row, _COL_DOMAIN, domain_cell)

            ranges_cell = QTableWidgetItem(ranges)
            ranges_cell.setFont(_mono())
            ranges_cell.setToolTip(ranges)
            self._table.setItem(main_row, _COL_RANGES, ranges_cell)

            type_cell = QTableWidgetItem("user" if item.get("user_done") else "auto")
            self._table.setItem(main_row, _COL_TYPE, type_cell)

            # detail-строка: чипы стратегий со снятием запрета (скрыта, если не раскрыто)
            detail_row = self._table.rowCount()
            self._table.insertRow(detail_row)
            self._table.setCellWidget(detail_row, 0, self._make_detail_box(domain, strategies))
            self._table.setSpan(detail_row, 0, 1, len(_HEADERS))
            self._table.setRowHidden(detail_row, not open_)

    def _make_detail_box(self, domain: str, strategies: list[int]) -> QWidget:
        """Box detail-строки: чипы «N ✕» со снятием запрета (аналог .detail-box)."""
        box = QWidget()
        layout = QHBoxLayout(box)
        layout.setContentsMargins(24, 2, 8, 2)
        if not strategies:
            note = QLabel("Нет запрещённых стратегий")
            layout.addWidget(note)
        for strategy in strategies:
            chip = QPushButton(f"{strategy} ✕")
            chip.setToolTip(f"Снять запрет стратегии {strategy}")
            chip.clicked.connect(
                lambda _checked=False, d=domain, s=strategy: self._unblock(d, s)
            )
            layout.addWidget(chip)
        layout.addStretch(1)
        return box

    def _toggle_detail(self, domain: str) -> None:
        """Клик по шеврону: показать/скрыть detail-строку домена."""
        open_ = domain in self._expanded
        if open_:
            self._expanded.discard(domain)
        else:
            self._expanded.add(domain)
        # Перерисовка не нужна: достаточно переставить скрытие и текст кнопки.
        for row in range(self._table.rowCount()):
            toggle = self._table.cellWidget(row, _COL_TOGGLE)
            if isinstance(toggle, QPushButton):
                item = self._table.item(row, _COL_DOMAIN)
                if item is not None and item.text() == domain:
                    detail_row = row + 1
                    self._table.setRowHidden(detail_row, open_)
                    toggle.setText("▸" if open_ else "▾")

    def _set_busy(self, busy: bool) -> None:
        """Синхронный аналог setLoading: кнопки и таблица недоступны на время операции."""
        self._busy = busy
        for button in self._busy_buttons:
            button.setEnabled(not busy)
        self._table.setEnabled(not busy)


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка стыка фундамента: строит страницу «Блокировки»."""
    return _BlockedPage(bridge, call_service)
