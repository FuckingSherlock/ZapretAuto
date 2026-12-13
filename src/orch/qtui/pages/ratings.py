"""Страница «Рейтинги» — Qt-перенос js/pages/ratings.js.

Поведение 1:1 с веб-фронтом (src/orch/ui/static/js/pages/ratings.js,
разметка #page-ratings в index.html):

- рейтинги доменов/стратегий: ``svc.ratings(limit=100)`` → {rows:
  [{domain, entries: [{strategy, successes, failures, rate}]}]};
- компактная таблица: строка = домен (лучшая стратегия, успехи/неудачи, %);
- фильтр по подстроке домена (клиентский, с дебаунсом 200 мс — QTimer);
- сортировка по клику на заголовок (QHeaderView, включена у QTableWidget),
  базовый порядок — по активности (всего попыток) по убыванию, как render()
  в js;
- детали по стратегиям выбранного домена — панель под таблицей (аналог
  раскрываемой detail-строки с шевроном в js);
- очистка истории домена (``svc.history_clear({"domain": d})``) и всей
  истории (``svc.history_clear({})``) — с confirm (QMessageBox.question).

Все обращения к сервису — ТОЛЬКО через переданный ``call_service``. Ошибки
— инлайн-зона статуса. Цвета не хардкодим (тема из theme.qss), монолитный
шрифт для деталей — явно QFont("Consolas"). В js автообновления нет —
обновление только по кнопке, таймер не ставим.
"""
from __future__ import annotations

import math
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

# get_service импортируется только чтобы строить op-callable для call_service;
# имя берётся в момент вызова op — тесты подменяют атрибут модуля.
from orch.service.commands import get_service

# Лучшая стратегия считается только по записям с достаточным числом попыток
# (как MIN_ATTEMPTS_FOR_BEST в js).
_MIN_ATTEMPTS_FOR_BEST = 3

# Лимит строк рейтингов — как getRatings(100) в js.
_RATINGS_LIMIT = 100

# Роль для сортировки колонок (числа и «№ N» сортируем по значению, не по тексту).
_SORT_ROLE = Qt.ItemDataRole.UserRole


def _mono_font() -> QFont:
    """Монолитный шрифт для деталей — задаём явно, независимо от темы."""
    font = QFont("Consolas")
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def _data_of(payload: Any) -> Any:
    """JS dataOf(): payload с обёрткой {data: ...} разворачиваем, иначе как есть."""
    if isinstance(payload, dict) and "data" in payload:
        return payload.get("data")
    return payload


def _entry_ok(entry: dict) -> int:
    """JS entryOk(): Number(e.successes) || 0."""
    try:
        return int(float(entry.get("successes")) or 0)
    except (TypeError, ValueError):
        return 0


def _entry_fail(entry: dict) -> int:
    """JS entryFail(): Number(e.failures) || 0."""
    try:
        return int(float(entry.get("failures")) or 0)
    except (TypeError, ValueError):
        return 0


def _totals(row: dict) -> tuple[int, int]:
    """Суммарные успехи/неудачи по всем записям домена (JS totals())."""
    ok = fail = 0
    entries = row.get("entries") or []
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict):
                ok += _entry_ok(entry)
                fail += _entry_fail(entry)
    return ok, fail


def _activity(row: dict) -> int:
    """Активность домена = всего попыток (JS activity())."""
    ok, fail = _totals(row)
    return ok + fail


def _entry_rate_pct(entry: dict) -> float:
    """JS entryRatePct(): rate может прийти долей (<=1) или процентами."""
    try:
        rate = float(entry.get("rate"))
    except (TypeError, ValueError):
        rate = math.nan
    ok = _entry_ok(entry)
    fail = _entry_fail(entry)
    total = ok + fail
    if math.isfinite(rate) and total > 0:
        return rate * 100 if rate <= 1 else rate
    return (ok / total) * 100 if total > 0 else 0.0


def _best_entry(row: dict) -> tuple[str, float] | None:
    """JS bestEntry(): максимум rate среди записей с попытками >= MIN_ATTEMPTS_FOR_BEST."""
    best: tuple[str, float] | None = None
    entries = row.get("entries") or []
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            attempts = _entry_ok(entry) + _entry_fail(entry)
            if attempts < _MIN_ATTEMPTS_FOR_BEST:
                continue
            rate = _entry_rate_pct(entry)
            if best is None or rate > best[1]:
                best = (str(entry.get("strategy", "")), rate)
    return best


class _SortItem(QTableWidgetItem):
    """QTableWidgetItem с сортировкой по _SORT_ROLE (число), а не по тексту.

    Нужно для «Лучшая» (текст «№ N», сортировка по rate) и «Успешность»
    (текст «N%», сортировка по проценту).
    """

    def __lt__(self, other: QTableWidgetItem) -> bool:  # noqa: N802 (Qt-оператор)
        left = self.data(_SORT_ROLE)
        right = other.data(_SORT_ROLE)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return left < right
        return super().__lt__(other)


class _RatingsPage(QWidget):
    """Страница «Рейтинги»: таблица доменов + детали + очистка истории."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        # bridge — QObject с сигналами status/log/... (duck typing); эта
        # страница в вебе на события не подписана, объект только храним.
        self._bridge = bridge
        self._call_service = call_service
        self._loaded_once = False  # аналог loadedOnce в app.js — ленивая загрузка

        self._all_rows: list[dict] = []  # полный ответ /api/ratings (без фильтра)
        self._selected_domain: str | None = None  # аналог expanded в js (один домен)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        title = QLabel("Рейтинги")
        root.addWidget(title)
        desc = QLabel(
            "Успешность стратегий по доменам. Выбор строки — детали по стратегиям."
        )
        desc.setWordWrap(True)
        root.addWidget(desc)

        # Тулбар: фильтр + ↻ Обновить + 🗑 Очистить всю историю (аналог .toolbar).
        toolbar = QHBoxLayout()
        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText("Фильтр по домену…")
        self.btn_reload = QPushButton("↻ Обновить")
        self.btn_reload.clicked.connect(self._reload)
        self.btn_clear_all = QPushButton("🗑 Очистить всю историю")
        self.btn_clear_all.clicked.connect(self._clear_all_clicked)
        toolbar.addWidget(self.filter_input, 1)
        toolbar.addWidget(self.btn_reload)
        toolbar.addWidget(self.btn_clear_all)
        root.addLayout(toolbar)

        # Дебаунс фильтра — аналог debounce(render, 200) в js.
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(200)
        self._filter_timer.timeout.connect(self._render)
        self.filter_input.textChanged.connect(
            lambda _text: self._filter_timer.start()
        )

        # Сводка: «Доменов в истории: N · по фильтру: M» (аналог #ratings-counts).
        self.counts_label = QLabel("")
        root.addWidget(self.counts_label)

        # Таблица доменов (аналог #ratings-table).
        self._table = QTableWidget(0, 5, self)
        self._table.setHorizontalHeaderLabels(
            ["Домен", "Лучшая", "Успехи", "Неудачи", "Успешность"]
        )
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(True)
        # Сортировка по клику на заголовок — контрактом стыка (QHeaderView).
        self._table.setSortingEnabled(True)
        self._table.itemSelectionChanged.connect(self._on_selection_changed)
        root.addWidget(self._table, 1)

        # Аналог .empty-table-note #ratings-empty.
        self.empty_note = QLabel("История пока пуста — запустите оркестратор.")
        self.empty_note.setVisible(False)
        root.addWidget(self.empty_note)

        # Детали выбранного домена — аналог раскрываемой detail-строки в js.
        self.details_title = QLabel("Детали по стратегиям")
        root.addWidget(self.details_title)
        self.details_box = QPlainTextEdit()
        self.details_box.setReadOnly(True)
        self.details_box.setFont(_mono_font())
        self.details_box.setMaximumHeight(160)
        self.details_box.setPlainText("Выберите домен в таблице.")
        root.addWidget(self.details_box)

        details_row = QHBoxLayout()
        self.btn_clear_domain = QPushButton("🗑 Очистить историю домена")
        self.btn_clear_domain.setEnabled(False)
        self.btn_clear_domain.clicked.connect(self._clear_domain_clicked)
        details_row.addWidget(self.btn_clear_domain)
        details_row.addStretch(1)
        root.addLayout(details_row)

        # Инлайн-зона статуса: успехи (аналог toast) и ошибки (traceback
        # выделяется мышью).
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        root.addWidget(self.status_label)

    # ==================== служебное ====================

    def _set_status(self, message: str) -> None:
        """Инлайн-статус: аналоги toast/toastError со страницы."""
        self.status_label.setText(message)

    def _on_error(self, message: str) -> None:
        """on_error от call_service: строка с traceback — целиком в статус."""
        self._set_status(str(message))

    def _begin_loading(self) -> None:
        """Аналог setLoading: индикатор «Загрузка…» только если статус пуст —

        toast-сообщения («История очищена» и т.п.) успешным reload НЕ
        затираем: в вебе тост живёт 3.5 c, у нас статус-зона персистентна.
        """
        if not self.status_label.text():
            self._set_status("Загрузка…")

    def _end_loading(self) -> None:
        """Сбрасываем только индикатор загрузки, не чужой toast/ошибку."""
        if self.status_label.text() == "Загрузка…":
            self._set_status("")

    # ==================== загрузка ====================

    def _reload(self) -> None:
        """GET /api/ratings?limit=100 → svc.ratings(100)."""
        self._begin_loading()

        def op() -> Any:
            svc = get_service()
            return svc.ratings(_RATINGS_LIMIT)

        self._call_service(op, self._on_ratings_loaded, self._on_error)

    def _on_ratings_loaded(self, payload: Any) -> None:
        data = _data_of(payload)
        if not isinstance(data, dict):
            data = {}
        rows = data.get("rows") or []
        if not isinstance(rows, list):
            rows = []
        self._all_rows = [r for r in rows if isinstance(r, dict)]
        self._render()
        self._end_loading()

    # ==================== рендер таблицы ====================

    def _render(self) -> None:
        """Фильтр по подстроке домена + сортировка по активности (аналог render() в js)."""
        needle = self.filter_input.text().strip().lower()
        filtered = [
            row
            for row in self._all_rows
            if not needle or needle in str(row.get("domain", "")).lower()
        ]
        # Базовый порядок — по активности по убыванию (как sort в js).
        filtered.sort(key=_activity, reverse=True)

        self.counts_label.setText(
            f"Доменов в истории: {len(self._all_rows)}"
            + (f" · по фильтру: {len(filtered)}" if needle else "")
        )
        self.empty_note.setVisible(not filtered)

        # Выбранный домен переживает перерендер (аналог expanded в js):
        # setRowCount(0) сбрасывает выделение и глушит _selected_domain через
        # itemSelectionChanged, поэтому запоминаем и восстанавливаем.
        selected = self._selected_domain

        # Во время заполнения сортировку выключаем (стандартный паттерн
        # QTableWidget), восстановленный порядок — вставки.
        self._table.setSortingEnabled(False)
        self._table.setRowCount(0)
        for row in filtered:
            self._add_domain_row(row)
        self._table.setSortingEnabled(True)

        self._selected_domain = selected
        self._restore_selection()

    def _add_domain_row(self, row: dict) -> None:
        """Строка домена: домен · лучшая · успехи · неудачи · успешность."""
        domain = str(row.get("domain", ""))
        ok, fail = _totals(row)
        total = ok + fail
        rate = round((ok / total) * 100) if total > 0 else 0
        best = _best_entry(row)

        idx = self._table.rowCount()
        self._table.insertRow(idx)

        domain_item = QTableWidgetItem(domain)
        domain_item.setData(Qt.ItemDataRole.UserRole, domain)
        domain_item.setFont(_mono_font())  # аналог .mono-cell
        self._table.setItem(idx, 0, domain_item)

        best_item = _SortItem(f"№ {best[0]}" if best else "—")
        best_item.setData(_SORT_ROLE, round(best[1]) if best else -1)
        if best:
            best_item.setToolTip(
                f"rate {round(best[1])}% ({_MIN_ATTEMPTS_FOR_BEST}+ попыток)"
            )
        self._table.setItem(idx, 1, best_item)

        ok_item = _SortItem()
        ok_item.setData(Qt.ItemDataRole.DisplayRole, ok)
        ok_item.setData(_SORT_ROLE, ok)
        self._table.setItem(idx, 2, ok_item)

        fail_item = _SortItem()
        fail_item.setData(Qt.ItemDataRole.DisplayRole, fail)
        fail_item.setData(_SORT_ROLE, fail)
        self._table.setItem(idx, 3, fail_item)

        rate_item = _SortItem(f"{rate}%")
        rate_item.setData(_SORT_ROLE, rate)
        self._table.setItem(idx, 4, rate_item)

    def _restore_selection(self) -> None:
        """После перерендера возвращаем выбор домена (аналог expanded в js)."""
        if not self._selected_domain:
            self._show_details(None)
            return
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == self._selected_domain:
                self._table.selectRow(row)
                self._show_details(self._selected_domain)
                return
        # Домена больше нет (история очищена) — детали гасим.
        self._selected_domain = None
        self._show_details(None)

    # ==================== детали по стратегиям ====================

    def _on_selection_changed(self) -> None:
        rows = self._table.selectionModel().selectedRows()
        if not rows:
            self._selected_domain = None
            self._show_details(None)
            return
        item = self._table.item(int(rows[0].row()), 0)
        domain = item.data(Qt.ItemDataRole.UserRole) if item else None
        self._selected_domain = str(domain) if domain else None
        self._show_details(self._selected_domain)

    def _show_details(self, domain: str | None) -> None:
        """Панель деталей — аналог buildEntries() в js."""
        self.btn_clear_domain.setEnabled(domain is not None)
        if not domain:
            self.details_title.setText("Детали по стратегиям")
            self.details_box.setPlainText("Выберите домен в таблице.")
            return

        self.details_title.setText(f"Детали по стратегиям: {domain}")
        entries = self._entries_of(domain)
        if entries is None:
            self.details_box.setPlainText("Выберите домен в таблице.")
            return

        rows: list[tuple[dict, int, int]] = []
        skipped = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ok = _entry_ok(entry)
            fail = _entry_fail(entry)
            if ok + fail == 0:
                skipped += 1  # без попыток — свёрнутый хвост (как в js)
                continue
            rows.append((entry, ok, fail))
        # По успешности, затем по числу попыток (как sort в buildEntries).
        rows.sort(key=lambda t: (t[1], t[1] + t[2]), reverse=True)

        lines = [
            f"№ {entry.get('strategy', '')}  🟢 {ok} · 🔴 {fail} · {round((ok / (ok + fail)) * 100)}%"
            for entry, ok, fail in rows
        ]
        if skipped > 0:
            lines.append(f"и ещё {skipped} стратегий без попыток")
        if not rows and not skipped:
            lines.append("Нет данных по стратегиям")
        self.details_box.setPlainText("\n".join(lines))

    def _entries_of(self, domain: str) -> list[Any] | None:
        """Записи стратегий домена из последнего ответа /api/ratings."""
        for row in self._all_rows:
            if str(row.get("domain", "")) == domain:
                entries = row.get("entries") or []
                return entries if isinstance(entries, list) else []
        return None

    # ==================== очистка истории ====================

    def _clear_domain_clicked(self) -> None:
        """DELETE /api/history {domain} — деструктивное, с confirm."""
        domain = self._selected_domain
        if not domain:
            return
        answer = QMessageBox.question(
            self,
            "Очистить историю домена?",
            f"История обучения для {domain} будет удалена. "
            "Оркестратор начнёт перебор стратегий для этого домена заново.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        def op() -> Any:
            svc = get_service()
            return svc.history_clear({"domain": domain})

        def on_done(_payload: Any) -> None:
            # Аналог js: expanded.delete(domain) + toast + reload.
            self._selected_domain = None
            self._set_status(f"История {domain} очищена")
            self._reload()

        self._call_service(op, on_done, self._on_error)

    def _clear_all_clicked(self) -> None:
        """DELETE /api/history {} — деструктивное, с confirm."""
        answer = QMessageBox.question(
            self,
            "Очистить всю историю?",
            "Вся история обучения будет удалена. Рейтинги обнулятся.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        def op() -> Any:
            svc = get_service()
            return svc.history_clear({})

        def on_done(_payload: Any) -> None:
            # Аналог js: expanded.clear() + toast + reload.
            self._selected_domain = None
            self._set_status("История очищена")
            self._reload()

        self._call_service(op, on_done, self._on_error)

    # ==================== показ страницы ====================

    def showEvent(self, event) -> None:  # noqa: N802 (Qt-имя)
        super().showEvent(event)
        # Ленивая первая загрузка — аналог pageLoaders/loadedOnce в app.js.
        if not self._loaded_once:
            self._loaded_once = True
            self._reload()


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка входа страницы по контракту реестра orch.qtui.pages."""
    return _RatingsPage(bridge, call_service)
