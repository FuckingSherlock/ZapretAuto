# -*- coding: utf-8 -*-
"""Страница «Whitelist» — Qt-перенос js/pages/whitelist.js (+ блок #page-whitelist).

Домены, исключаемые из перехвата: GET /api/whitelist (svc.whitelist_list),
добавление (POST → svc.whitelist_add) и удаление (DELETE → svc.whitelist_remove).
Изменения применяются живому движку через hup-reload, рестарт не нужен —
подтверждение-модалки нет (паритет js: remove/add без confirmModal).

Пользовательский список — таблица-чипы с удалением; базовый список —
read-only таблица (аналог свёрнутого details-блока).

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

_COL_DOMAIN, _COL_ACTION = range(2)
_HEADERS = ["Домен", ""]


def _data_of(payload: Any) -> Any:
    """{ok, data} → data (паритет dataOf): сервис отдаёт данные напрямую."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _mono() -> QFont:
    """Монолитный шрифт для доменов (аналог .mono / чипов)."""
    return QFont("Consolas")


def _first_line(text: str) -> str:
    """on_error приходит с traceback — для инлайн-зоны берём первую строку."""
    return (text or "").strip().splitlines()[0] if (text or "").strip() else "неизвестная ошибка"


def _make_table(headers: list[str]) -> QTableWidget:
    """Read-only таблица (аналог <ul class="chip-list"> / <table class="table">)."""
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.horizontalHeader().setStretchLastSection(True)
    return table


class _WhitelistPage(QWidget):
    """Страница «Whitelist»: пользовательский + базовый списки, add/remove."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge  # duck typing: сигналы bridge (здесь не читаются)
        self._call = call_service
        self._busy = False

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        title = QLabel("Whitelist")
        title_font = QFont()
        title_font.setPointSize(14)
        title_font.setBold(True)
        title.setFont(title_font)
        root.addWidget(title)

        desc = QLabel(
            "Домены, исключаемые из перехвата. Изменения применяются живому движку "
            "через hup-reload, рестарт не нужен."
        )
        desc.setWordWrap(True)
        root.addWidget(desc)

        card = QGroupBox("Пользовательский список")
        card.setObjectName("wl-card")
        card_layout = QVBoxLayout(card)

        # counts-строка справа от заголовка (паритет .card-title-right #wl-counts)
        self._counts = QLabel("")
        self._counts.setObjectName("wl-counts")
        card_layout.addWidget(self._counts)

        form = QHBoxLayout()
        self._new_domain = QLineEdit()
        self._new_domain.setObjectName("wl-new-domain")
        self._new_domain.setPlaceholderText("Домен (например: example.com)")
        form.addWidget(self._new_domain, stretch=1)

        self._add_btn = QPushButton("➕ Добавить")
        self._add_btn.setObjectName("wl-add")
        form.addWidget(self._add_btn)
        card_layout.addLayout(form)

        self._user_table = _make_table(_HEADERS)
        self._user_table.setObjectName("wl-user-list")
        self._user_table.horizontalHeader().setSectionResizeMode(
            _COL_DOMAIN, QHeaderView.ResizeMode.Stretch
        )
        # Чипы однострочные: заголовок скрыт, высота — по содержимому.
        self._user_table.horizontalHeader().setVisible(False)
        self._user_table.setMaximumHeight(220)
        card_layout.addWidget(self._user_table)

        self._user_empty = QLabel("Список пуст")
        self._user_empty.setObjectName("wl-user-empty")
        self._user_empty.hide()
        card_layout.addWidget(self._user_empty)
        root.addWidget(card)

        # ---- Базовый список — только чтение (аналог <details> из js) ----
        default_card = QGroupBox()
        default_card.setObjectName("wl-default-card")
        default_layout = QVBoxLayout(default_card)

        self._default_title = QLabel("Базовый список (0) — только чтение")
        self._default_title.setObjectName("wl-default-title")
        default_layout.addWidget(self._default_title)

        self._default_table = _make_table(["Домен"])
        self._default_table.setObjectName("wl-default-list")
        self._default_table.horizontalHeader().setVisible(False)
        self._default_table.setMaximumHeight(220)
        default_layout.addWidget(self._default_table)
        root.addWidget(default_card)

        root.addStretch(1)

        # ---- Инлайн-зона статуса (замена toast-контейнеру) ----
        self._status = QLabel("")
        self._status.setObjectName("wl-status")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        self._busy_buttons = [self._add_btn]

        self._add_btn.clicked.connect(lambda: self._add())
        # Enter в поле домена — добавить (паритет keydown-обработчика из js).
        self._new_domain.returnPressed.connect(lambda: self._add())

        self._reload()

    # ---------------- service-обращения (только через call_service) ----------------

    def _reload(self) -> None:
        """GET /api/whitelist → {default: [..], user: [..]}."""
        if self._busy:
            return
        self._set_busy(True)
        self._call(lambda: get_service().whitelist_list(), self._on_loaded, self._on_error)

    def _add(self) -> None:
        """POST /api/whitelist {domain} — регенерация whitelist + hup живого движка."""
        domain = self._new_domain.text().strip()
        if not domain:
            self._status.setText("Укажите домен")
            return
        self._set_busy(True)
        self._call(
            lambda: get_service().whitelist_add({"domain": domain}),
            lambda _result: self._on_mutated(f"{domain} добавлен в whitelist (hup-reload)", domain),
            self._on_error,
        )

    def _remove(self, domain: str) -> None:
        """DELETE /api/whitelist {domain} — регенерация whitelist + hup живого движка."""
        self._set_busy(True)
        self._call(
            lambda: get_service().whitelist_remove({"domain": domain}),
            lambda _result: self._on_mutated(f"{domain} удалён из whitelist (hup-reload)"),
            self._on_error,
        )

    # ---------------- колбэки call_service (UI-поток) ----------------

    def _on_loaded(self, payload: Any) -> None:
        """Рендер ответа whitelist_list: user-чипы + default-список + counts."""
        data = _data_of(payload) or {}
        user = [str(d) for d in (data.get("user") or [])]
        default = [str(d) for d in (data.get("default") or [])]
        self._render_user(user)
        self._render_default(default)
        self._counts.setText(f"пользовательских: {len(user)} · базовых: {len(default)}")
        self._set_busy(False)

    def _on_mutated(self, message: str, clear_input: str | None = None) -> None:
        """Успешная мутация: тост-статус → очистка поля → перечитывание списка."""
        self._status.setText(message)
        if clear_input is not None:
            self._new_domain.clear()
        self._set_busy(False)
        self._reload()

    def _on_error(self, text: str) -> None:
        """on_error(str с traceback) → инлайн-зона статуса; контролы разблокируются."""
        self._status.setText("⚠ " + _first_line(text))
        self._set_busy(False)

    # ---------------- рендер ----------------

    def _render_user(self, domains: list[str]) -> None:
        """Пользовательские домены: строка-чип с ✕-удалением (паритет renderUser)."""
        self._user_table.setRowCount(0)
        self._user_empty.setVisible(not domains)
        for domain in domains:
            row = self._user_table.rowCount()
            self._user_table.insertRow(row)
            cell = QTableWidgetItem(domain)
            cell.setFont(_mono())
            self._user_table.setItem(row, _COL_DOMAIN, cell)
            remove_btn = QPushButton("✕")
            remove_btn.setToolTip("Удалить")
            remove_btn.clicked.connect(lambda _checked=False, d=domain: self._remove(d))
            self._user_table.setCellWidget(row, _COL_ACTION, remove_btn)

    def _render_default(self, domains: list[str]) -> None:
        """Базовый список (read-only) + счётчик в заголовке (паритет renderDefault)."""
        self._default_table.setRowCount(0)
        self._default_title.setText(f"Базовый список ({len(domains)}) — только чтение")
        if not domains:
            self._default_table.insertRow(0)
            note = QTableWidgetItem("Базовый список пуст")
            note.setFlags(Qt.ItemFlag.NoItemFlags)
            note.setFont(_mono())
            self._default_table.setItem(0, 0, note)
            return
        for domain in domains:
            row = self._default_table.rowCount()
            self._default_table.insertRow(row)
            cell = QTableWidgetItem(domain)
            cell.setFont(_mono())
            self._default_table.setItem(row, 0, cell)

    def _set_busy(self, busy: bool) -> None:
        """Кнопки и таблицы недоступны на время операции (аналог setLoading)."""
        self._busy = busy
        for button in self._busy_buttons:
            button.setEnabled(not busy)
        self._user_table.setEnabled(not busy)


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка стыка фундамента: строит страницу «Whitelist»."""
    return _WhitelistPage(bridge, call_service)
