# -*- coding: utf-8 -*-
"""Страница «Локи» — Qt-перенос js/pages/locked.js (+ блок #page-locked в index.html).

Закреплённые стратегии по доменам: GET /api/locked (svc.locked_list),
ручной user-lock (POST /api/locked → svc.user_lock) и unlock
(DELETE /api/locked → svc.user_unlock). Обе мутации рестартуют движок на
бэке — поэтому каждое действие подтверждается модально с предупреждением
RESTART_WARNING (паритет confirmModal/RESTART_WARNING из js/modal.js).

Контракт стыка: create_page(bridge, call_service) -> QWidget; ВСЕ обращения
к сервису — только через call_service (op в QThreadPool-воркере, колбэки в
UI-потоке). bridge не используется списковой страницей напрямую (duck typing,
ссылка сохранена для будущих live-обновлений).
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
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

# Fallback-набор askey (паритет ASKEYS_FALLBACK из js/pages/locked.js);
# фактические askeys приходят в ответе locked_list и пополняют комбобоксы.
ASKEYS_FALLBACK = [
    "tls", "http", "quic", "discord", "wireguard", "mtproto", "dns", "stun", "unknown",
]

# Предупреждение для операций, рестартящих движок (паритет js/modal.js).
RESTART_WARNING = (
    "Движок будет перезапущен. UDP-локи (голос) сбросятся — нужен перезаход в канал."
)

_COL_DOMAIN, _COL_ASKEY, _COL_STRATEGY, _COL_TYPE, _COL_ACTION = range(5)
_HEADERS = ["Домен", "AS", "Стратегия", "Тип", ""]


def _confirm(parent: QWidget | None, title: str, text: str, ok_text: str) -> bool:
    """Модальное подтверждение (аналог confirmModal: title/text/okLabel).

    Вынесено на уровень модуля, чтобы тесты подменяли его monkeypatch-ем:
    в offscreen-режиме QMessageBox.exec() заблокировал бы цикл событий.
    """
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    ok = box.addButton(ok_text, QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
    box.exec()
    return box.clickedButton() is ok


def _data_of(payload: Any) -> Any:
    """{ok, data} → data (паритет dataOf из js/pages/locked.js): сервис отдаёт данные напрямую."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _mono() -> QFont:
    """Монолитный шрифт для технических колонок (аналог .mono-cell)."""
    return QFont("Consolas")


def _first_line(text: str) -> str:
    """on_error приходит с traceback — для инлайн-зоны берём первую строку."""
    return (text or "").strip().splitlines()[0] if (text or "").strip() else "неизвестная ошибка"


def _make_table(headers: list[str]) -> QTableWidget:
    """Read-only таблица (аналог <table class="table">): без редактирования и выделения."""
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.horizontalHeader().setStretchLastSection(True)
    return table


class _LockedPage(QWidget):
    """Страница «Локи»: список locked-стратегий + ручной add/unlock."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge  # duck typing: сигналы status/log/error/... (здесь не читаются)
        self._call = call_service
        self._busy = False
        self._askeys: list[str] = list(ASKEYS_FALLBACK)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        title = QLabel("Локи")
        title_font = QFont()
        title_font.setPointSize(14)
        title_font.setBold(True)
        title.setFont(title_font)
        root.addWidget(title)

        desc = QLabel(
            "Закреплённые стратегии по доменам. Автолоки ставит оркестратор, "
            "пользовательские — вручную."
        )
        desc.setWordWrap(True)
        root.addWidget(desc)

        # ---- Карточка «Список» (аналог .card с toolbar/counts/table) ----
        list_card = QGroupBox()
        list_card.setObjectName("locked-list-card")
        card_layout = QVBoxLayout(list_card)

        toolbar = QHBoxLayout()
        self._filter = QLineEdit()
        self._filter.setObjectName("locked-filter")
        self._filter.setPlaceholderText("Фильтр по домену…")
        self._filter.setClearButtonEnabled(True)
        toolbar.addWidget(self._filter, stretch=1)

        self._askey_combo = QComboBox()
        self._askey_combo.setObjectName("locked-askey")
        toolbar.addWidget(self._askey_combo)

        self._reload_btn = QPushButton("↻")
        self._reload_btn.setObjectName("locked-reload")
        self._reload_btn.setToolTip("Обновить")
        toolbar.addWidget(self._reload_btn)
        card_layout.addLayout(toolbar)

        self._counts = QLabel("")
        self._counts.setObjectName("locked-counts")
        card_layout.addWidget(self._counts)

        self._table = _make_table(_HEADERS)
        self._table.setObjectName("locked-table")
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_DOMAIN, QHeaderView.ResizeMode.Stretch
        )
        card_layout.addWidget(self._table, stretch=1)
        root.addWidget(list_card, stretch=1)

        # ---- Карточка «Залочить вручную» ----
        manual_card = QGroupBox("Залочить вручную")
        manual_card.setObjectName("locked-manual-card")
        manual_layout = QVBoxLayout(manual_card)

        form = QHBoxLayout()
        self._new_domain = QLineEdit()
        self._new_domain.setObjectName("locked-new-domain")
        self._new_domain.setPlaceholderText("Домен (например: youtube.com)")
        form.addWidget(self._new_domain, stretch=1)

        self._new_askey = QComboBox()
        self._new_askey.setObjectName("locked-new-askey")
        form.addWidget(self._new_askey)

        self._new_strategy = QLineEdit()
        self._new_strategy.setObjectName("locked-new-strategy")
        self._new_strategy.setPlaceholderText("№")
        self._new_strategy.setMaximumWidth(80)
        form.addWidget(self._new_strategy)

        self._apply_btn = QPushButton("🔒 Залочить")
        self._apply_btn.setObjectName("locked-new-apply")
        form.addWidget(self._apply_btn)
        manual_layout.addLayout(form)

        hint = QLabel(
            "Управляющий ключ AS (askey): tls, http, quic, discord, wireguard, "
            "mtproto, dns, stun, unknown."
        )
        hint.setWordWrap(True)
        manual_layout.addWidget(hint)
        root.addWidget(manual_card)

        # ---- Инлайн-зона статуса (замена toast-контейнеру) ----
        self._status = QLabel("")
        self._status.setObjectName("locked-status")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        # Кнопки, дизейблящиеся на время любой операции call_service.
        self._busy_buttons = [self._reload_btn, self._apply_btn]

        # Дебаунс фильтра (паритет debounce(reload, 350) из js).
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(350)
        self._filter_timer.timeout.connect(self._reload)
        self._filter.textChanged.connect(lambda _text: self._filter_timer.start())
        self._askey_combo.currentIndexChanged.connect(self._reload)
        self._reload_btn.clicked.connect(self._reload)
        self._apply_btn.clicked.connect(self._lock_manual)

        self._fill_askey_combo(self._askey_combo, with_all=True)
        self._fill_askey_combo(self._new_askey, with_all=False)
        self._reload()

    # ---------------- service-обращения (только через call_service) ----------------

    def _reload(self) -> None:
        """GET /api/locked?filter=&askey= → {askeys, items, counts, shown}."""
        if self._busy:
            return
        self._set_busy(True)
        filter_text = self._filter.text().strip()
        askey = str(self._askey_combo.currentData() or "")
        self._call(
            lambda: get_service().locked_list(filter_text=filter_text, askey=askey),
            self._on_loaded,
            self._on_error,
        )

    def _lock_manual(self) -> None:
        """POST /api/locked {domain, askey, strategy} — user-lock (+рестарт если шёл)."""
        domain = self._new_domain.text().strip()
        askey = str(self._new_askey.currentData() or "")
        raw_strategy = self._new_strategy.text().strip()
        if not domain:
            self._status.setText("Укажите домен")
            return
        try:
            strategy = int(raw_strategy)
        except ValueError:
            self._status.setText("Укажите номер стратегии (целое число)")
            return
        ok = _confirm(
            self,
            "Залочить вручную?",
            f"{RESTART_WARNING}\n\nЗалочить {domain} [{askey.upper()}] "
            f"на стратегии {strategy}?",
            "🔒 Залочить",
        )
        if not ok:
            return
        self._set_busy(True)
        self._call(
            lambda: get_service().user_lock(
                {"domain": domain, "askey": askey, "strategy": strategy}
            ),
            lambda _result: self._on_mutated(
                f"{domain} залочен на стратегии {strategy}", clear_inputs=True
            ),
            self._on_error,
        )

    def _unlock(self, item: dict[str, Any]) -> None:
        """DELETE /api/locked {domain, askey} — unlock (user или auto, паритет unlock())."""
        kind = (
            "Пользовательский лок"
            if item.get("user_locked")
            else "Автолок (поставлен оркестратором)"
        )
        domain = str(item.get("domain") or "")
        askey = str(item.get("askey") or "")
        ok = _confirm(
            self,
            "Разлочить домен?",
            f"{RESTART_WARNING}\n\n{kind}: разлочить {domain} [{askey.upper()}]? "
            "Движок перезапустится штатно, перебор стратегий для цели начнётся заново. "
            "После переобучения оркестратор может залочить цель снова.",
            "🔓 Разлочить",
        )
        if not ok:
            return
        self._set_busy(True)
        self._call(
            lambda: get_service().user_unlock({"domain": domain, "askey": askey}),
            lambda _result: self._on_mutated(f"{domain} разлочен — начнётся переобучение"),
            self._on_error,
        )

    # ---------------- колбэки call_service (UI-поток) ----------------

    def _on_loaded(self, payload: Any) -> None:
        """Рендер ответа locked_list: counts + items + пополнение комбобоксов askey."""
        data = _data_of(payload) or {}
        askeys = data.get("askeys")
        if isinstance(askeys, list) and askeys:
            self._askeys = [str(a) for a in askeys]
            self._fill_askey_combo(self._askey_combo, with_all=True)
            self._fill_askey_combo(self._new_askey, with_all=False)
        counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        total = counts.get("total", counts.get("all")) if counts else None
        self._counts.setText(
            f"Показано: {len(items)}" + (f" из {total}" if total is not None else "")
        )
        self._render_items(items)
        self._set_busy(False)

    def _on_mutated(self, message: str, clear_inputs: bool = False) -> None:
        """Успешная мутация: тост-статус → очистка полей → перечитывание списка (как js)."""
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
            note = QTableWidgetItem("Нет залоченных доменов")
            note.setFlags(Qt.ItemFlag.NoItemFlags)
            self._table.setItem(0, 0, note)
            self._table.setSpan(0, 0, 1, len(_HEADERS))
            return
        for item in items:
            row = self._table.rowCount()
            self._table.insertRow(row)

            domain = str(item.get("domain") or "")
            domain_cell = QTableWidgetItem(domain)
            domain_cell.setFont(_mono())
            if item.get("is_blocked"):
                # Домен, по которому есть и запрещённые стратегии — помечаем ⛔.
                domain_cell.setText(f"{domain} ⛔")
                domain_cell.setToolTip("Есть запрещённые стратегии для этого домена")
            self._table.setItem(row, _COL_DOMAIN, domain_cell)

            askey_cell = QTableWidgetItem(str(item.get("askey") or "").upper())
            self._table.setItem(row, _COL_ASKEY, askey_cell)

            strategy_cell = QTableWidgetItem(str(item.get("strategy")))
            strategy_cell.setFont(_mono())
            self._table.setItem(row, _COL_STRATEGY, strategy_cell)

            type_cell = QTableWidgetItem("user" if item.get("user_locked") else "auto")
            self._table.setItem(row, _COL_TYPE, type_cell)

            unlock_btn = QPushButton("🔓")
            unlock_btn.setToolTip(
                "Разлочить (движок перезапустится штатно)"
                if item.get("user_locked")
                else "Разлочить автолок: движок перезапустится штатно, "
                "обучение цели начнётся заново"
            )
            # Автолоки тоже снимаются вручную: бэкенд не делает различий user/auto.
            unlock_btn.clicked.connect(lambda _checked=False, it=dict(item): self._unlock(it))
            self._table.setCellWidget(row, _COL_ACTION, unlock_btn)

    def _fill_askey_combo(self, combo: QComboBox, with_all: bool) -> None:
        """Пересборка комбобокса askey с сохранением выбора (паритет fillAskeySelect)."""
        prev = str(combo.currentData() or "")
        combo.blockSignals(True)
        combo.clear()
        if with_all:
            combo.addItem("Все AS", "")
        for askey in self._askeys:
            combo.addItem(askey.upper(), askey)
        combo.blockSignals(False)
        index = combo.findData(prev) if prev else -1
        combo.setCurrentIndex(index if index >= 0 else 0)

    def _set_busy(self, busy: bool) -> None:
        """Синхронный аналог setLoading: кнопки и таблица недоступны на время операции."""
        self._busy = busy
        for button in self._busy_buttons:
            button.setEnabled(not busy)
        self._table.setEnabled(not busy)


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка стыка фундамента: строит страницу «Локи»."""
    return _LockedPage(bridge, call_service)
