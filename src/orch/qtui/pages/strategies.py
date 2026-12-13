# -*- coding: utf-8 -*-
"""Страница «Стратегии» — Qt-перенос js/pages/strategies.js (+ блок #page-strategies).

Каталог стратегий из установленного оригинала Zapret:
- GET /api/strategies/catalog → svc.strategy_catalog_list (entries + counts);
- POST /api/strategies/catalog/toggle → svc.toggle_strategy_catalog_entry(catalog, key, enabled);
- POST /api/strategies/catalog/import → svc.import_strategy_catalog().

Включённые добавляются в конец соответствующего circular-блока при следующем
старте движка (hup/рестарт не требуется) — поэтому toggle без confirm-модалки.
Фильтр локальный (name+key+author, lowercase includes), рендер дешёвый —
дебаунса нет (паритет js). Рендер ограничен RENDER_CAP строками.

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
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from orch.service.commands import get_service  # только для построения op-callable

# Кап рендера: если после фильтра строк больше — показываем первые RENDER_CAP
# и плашку-подсказку (паритет js).
RENDER_CAP = 300

# Порядок чипов-счётчиков каталогов (паритет CATALOG_ORDER из js).
CATALOG_ORDER = ["tcp", "http80", "udp", "voice"]

_COL_KEY, _COL_NAME, _COL_CATALOG, _COL_LABEL, _COL_AUTHOR, _COL_ENABLED = range(6)
_HEADERS = ["Ключ", "Название", "Каталог", "Метка", "Автор", "Вкл"]


def _data_of(payload: Any) -> Any:
    """{ok, data} → data (паритет dataOf): сервис отдаёт данные напрямую."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _mono() -> QFont:
    """Монолитный шрифт для колонки ключей (аналог .mono-cell)."""
    return QFont("Consolas")


def _first_line(text: str) -> str:
    """on_error приходит с traceback — для инлайн-зоны берём первую строку."""
    return (text or "").strip().splitlines()[0] if (text or "").strip() else "неизвестная ошибка"


def _make_table(headers: list[str]) -> QTableWidget:
    """Read-only таблица каталога (чекбокс «Вкл» — единственное интерактивное поле)."""
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.horizontalHeader().setStretchLastSection(True)
    return table


class _StrategiesPage(QWidget):
    """Страница «Стратегии»: каталог, toggle enabled, импорт каталога."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge  # duck typing: сигналы bridge (здесь не читаются)
        self._call = call_service
        self._busy = False
        # Последний загруженный каталог и счётчики (паритет js: entries/counts/enabledCount).
        self._entries: list[dict[str, Any]] = []
        self._counts: dict[str, int] = {}
        self._enabled_count = 0
        # Отфильтрованный срез, по которому построены строки таблицы (row → entry).
        self._visible: list[dict[str, Any]] = []
        # Гард программных изменений чекбоксов (itemChanged не должен стрелять при заполнении).
        self._suppress = False

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        title = QLabel("Стратегии")
        title_font = QFont()
        title_font.setPointSize(14)
        title_font.setBold(True)
        title.setFont(title_font)
        root.addWidget(title)

        desc = QLabel(
            "Библиотека стратегий из установленного оригинала. Включённые добавляются "
            "в конец соответствующего circular-блока при следующем старте движка."
        )
        desc.setWordWrap(True)
        root.addWidget(desc)

        card = QGroupBox("Каталог стратегий")
        card.setObjectName("str-card")
        card_layout = QVBoxLayout(card)

        toolbar = QHBoxLayout()
        self._filter = QLineEdit()
        self._filter.setObjectName("str-filter")
        self._filter.setPlaceholderText("Фильтр по имени/ключу...")
        self._filter.setClearButtonEnabled(True)
        toolbar.addWidget(self._filter, stretch=1)

        self._reload_btn = QPushButton("↻")
        self._reload_btn.setObjectName("str-reload")
        self._reload_btn.setToolTip("Обновить")
        toolbar.addWidget(self._reload_btn)

        self._import_btn = QPushButton("↻ Импортировать каталог")
        self._import_btn.setObjectName("str-import")
        toolbar.addWidget(self._import_btn)
        card_layout.addLayout(toolbar)

        self._counts_label = QLabel("")
        self._counts_label.setObjectName("str-counts")
        card_layout.addWidget(self._counts_label)

        self._table = _make_table(_HEADERS)
        self._table.setObjectName("str-table")
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_NAME, QHeaderView.ResizeMode.Stretch
        )
        self._table.itemChanged.connect(self._on_item_changed)
        card_layout.addWidget(self._table, stretch=1)

        self._capped_note = QLabel("")
        self._capped_note.setObjectName("str-capped")
        self._capped_note.setWordWrap(True)
        self._capped_note.hide()
        card_layout.addWidget(self._capped_note)

        self._empty_note = QLabel("Каталог пуст — нажмите «Импортировать каталог»")
        self._empty_note.setObjectName("str-empty")
        self._empty_note.hide()
        card_layout.addWidget(self._empty_note)
        root.addWidget(card, stretch=1)

        # ---- Инлайн-зона статуса (замена toast-контейнеру) ----
        self._status = QLabel("")
        self._status.setObjectName("str-status")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        self._busy_buttons = [self._reload_btn, self._import_btn]

        self._filter.textChanged.connect(lambda _text: self._render_list())
        self._reload_btn.clicked.connect(lambda: self._reload())
        self._import_btn.clicked.connect(lambda: self._on_import())
        self._reload()

    # ---------------- service-обращения (только через call_service) ----------------

    def _reload(self) -> None:
        """GET /api/strategies/catalog → {entries, counts, enabled_count}."""
        if self._busy:
            return
        self._set_busy(True)
        self._call(
            lambda: get_service().strategy_catalog_list(),
            self._on_loaded,
            self._on_error,
        )

    def _on_toggle(self, entry: dict[str, Any], enabled: bool) -> None:
        """POST /api/strategies/catalog/toggle {catalog, key, enabled}.

        Чекбокс уже переключён пользователем; при ошибке возвращаем его
        (паритет onToggle из js). Счётчик включённых — из ответа бэкенда.
        """
        catalog = str(entry.get("catalog") or "")
        key = str(entry.get("key") or "")
        self._call(
            lambda: get_service().toggle_strategy_catalog_entry(catalog, key, enabled),
            lambda result: self._on_toggled(entry, enabled, _data_of(result) or {}),
            lambda text: self._on_toggle_error(entry, enabled, text),
        )

    def _on_import(self) -> None:
        """POST /api/strategies/catalog/import → перечитать strategies-блобы оригинала."""
        if self._busy:
            return
        self._set_busy(True)
        self._import_btn.setText("⏳ Импорт…")

        def _done(_result: Any) -> None:
            self._status.setText("Каталог стратегий импортирован")
            self._import_btn.setText("↻ Импортировать каталог")
            self._set_busy(False)
            self._reload()

        def _error(text: str) -> None:
            self._status.setText("⚠ " + _first_line(text))
            self._import_btn.setText("↻ Импортировать каталог")
            self._set_busy(False)

        self._call(lambda: get_service().import_strategy_catalog(), _done, _error)

    # ---------------- колбэки call_service (UI-поток) ----------------

    def _on_loaded(self, payload: Any) -> None:
        """Рендер каталога: entries + counts + enabled_count (паритет reload из js)."""
        data = _data_of(payload) or {}
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        self._entries = [dict(entry) for entry in entries if isinstance(entry, dict)]
        counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
        self._counts = counts
        if data.get("enabled_count") is not None:
            self._enabled_count = int(data.get("enabled_count") or 0)
        else:
            self._enabled_count = sum(1 for e in self._entries if e.get("enabled"))
        self._render_counts()
        self._render_list()
        self._set_busy(False)

    def _on_toggled(self, entry: dict[str, Any], enabled: bool, data: dict[str, Any]) -> None:
        """Успешный toggle: фиксируем enabled, обновляем счётчик, тост-статус."""
        entry["enabled"] = enabled
        if data.get("enabled_total") is not None:
            self._enabled_count = int(data.get("enabled_total") or 0)
        else:
            self._enabled_count = sum(1 for e in self._entries if e.get("enabled"))
        self._render_counts()
        key = str(entry.get("key") or "")
        self._status.setText(
            f"«{key}» {'включена' if enabled else 'выключена'} — "
            "применится при следующем старте движка"
        )

    def _on_toggle_error(self, entry: dict[str, Any], enabled: bool, text: str) -> None:
        """Ошибка toggle: возвращаем чекбокс в исходное состояние (паритет js)."""
        self._status.setText("⚠ " + _first_line(text))
        self._suppress = True
        try:
            self._set_entry_check_state(entry, not enabled)
        finally:
            self._suppress = False

    def _on_error(self, text: str) -> None:
        """on_error(str с traceback) → инлайн-зона статуса; контролы разблокируются."""
        self._status.setText("⚠ " + _first_line(text))
        self._set_busy(False)

    # ---------------- рендер ----------------

    def _filtered_entries(self) -> list[dict[str, Any]]:
        """Фильтр по name+key+author (lowercase includes, паритет js)."""
        query = self._filter.text().strip().lower()
        if not query:
            return self._entries
        return [
            entry
            for entry in self._entries
            if query in str(entry.get("name") or "").lower()
            or query in str(entry.get("key") or "").lower()
            or query in str(entry.get("author") or "").lower()
        ]

    def _render_counts(self) -> None:
        """Чипы-счётчики: tcp/http80/udp/voice (всего) + включено (паритет js)."""
        parts = [f"{name} {self._counts.get(name, 0)}" for name in CATALOG_ORDER]
        parts.append(f"включено {self._enabled_count}")
        self._counts_label.setText(" · ".join(parts))

    def _render_list(self) -> None:
        """Таблица каталога (не более RENDER_CAP строк за раз, паритет renderList)."""
        visible = self._filtered_entries()
        self._visible = visible

        self._suppress = True
        try:
            self._table.setRowCount(0)
            self._empty_note.setVisible(not visible)
            if len(visible) > RENDER_CAP:
                self._capped_note.setText(
                    f"Показано {RENDER_CAP} из {len(visible)} — уточните фильтр"
                )
                self._capped_note.show()
            else:
                self._capped_note.hide()
            for entry in visible[:RENDER_CAP]:
                row = self._table.rowCount()
                self._table.insertRow(row)

                key_cell = QTableWidgetItem(str(entry.get("key") or ""))
                key_cell.setFont(_mono())
                self._table.setItem(row, _COL_KEY, key_cell)

                self._table.setItem(row, _COL_NAME, QTableWidgetItem(str(entry.get("name") or "")))
                self._table.setItem(row, _COL_CATALOG, QTableWidgetItem(str(entry.get("catalog") or "")))

                label = str(entry.get("label") or "")
                self._table.setItem(row, _COL_LABEL, QTableWidgetItem(label if label else "—"))

                author = str(entry.get("author") or "")
                self._table.setItem(row, _COL_AUTHOR, QTableWidgetItem(author if author else "—"))

                enabled_cell = QTableWidgetItem()
                enabled_cell.setFlags(
                    Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                )
                enabled_cell.setToolTip(
                    "Включить/выключить (применится при следующем старте движка)"
                )
                enabled_cell.setCheckState(
                    Qt.CheckState.Checked if entry.get("enabled") else Qt.CheckState.Unchecked
                )
                self._table.setItem(row, _COL_ENABLED, enabled_cell)
        finally:
            self._suppress = False

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        """Чекбокс строки → toggle (паритет onToggle: сам чекбокс уже переключён)."""
        if self._suppress or item.column() != _COL_ENABLED:
            return
        row = item.row()
        if not (0 <= row < len(self._visible)):
            return
        entry = self._visible[row]
        enabled = item.checkState() == Qt.CheckState.Checked
        self._on_toggle(entry, enabled)

    def _set_entry_check_state(self, entry: dict[str, Any], enabled: bool) -> None:
        """Возврат чекбокса после ошибки: найти строку entry и вернуть её состояние."""
        for row in range(self._table.rowCount()):
            if row >= len(self._visible):
                break
            if self._visible[row] is entry:
                item = self._table.item(row, _COL_ENABLED)
                if item is not None:
                    item.setCheckState(
                        Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked
                    )
                break

    def _set_busy(self, busy: bool) -> None:
        """Кнопки недоступны на время операции; чекбоксы toggle — как в js (без блокировки)."""
        self._busy = busy
        for button in self._busy_buttons:
            button.setEnabled(not busy)


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка стыка фундамента: строит страницу «Стратегии»."""
    return _StrategiesPage(bridge, call_service)
