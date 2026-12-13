# -*- coding: utf-8 -*-
"""Главное окно Qt-GUI: sidebar-навигация + QStackedWidget + топбар.

Фундамент каркаса:

- навигация (QListWidget#sideNav) и контент (QStackedWidget) собираются из
  реестра страниц ``orch.qtui.pages.build_pages(bridge, call_service)``
  (контракт стыка; модули страниц фундамент НЕ импортирует напрямую);
  если реестр недоступен/пуст (страницы пишутся параллельно) — заглушки
  по фиксированному списку названий;
- топбар: статус-пилюля движка (QLabel#statusPill, QSS-хук [pillState=...]),
  кнопка «Запуск/Остановка движка» (QPushButton#btnEngineToggle) и «Выход»;
  пилюля и кнопка обновляются слотом apply_status из bridge.status;
- closeEvent = свернуть в трей: e.ignore() + hide(), сигнал hidden_to_tray
  (разовый balloon показывает TrayController).

Все тяжёлые операции уходят сигналами наружу (engine_toggle_requested,
app_quit_requested) — окно само не зовёт сервис.
"""
from __future__ import annotations

import sys
from typing import Any, Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

WINDOW_TITLE = "ZapretAuto"

# Ширина сайдбара — как в веб-UI (--sidebar-w: 232px).
SIDEBAR_WIDTH = 232

# Заглушки, когда build_pages недоступен/пуст: названия пунктов навигации
# (старый бриф фундамента; с живыми страницами порядок даёт реестр pages).
FALLBACK_PAGE_TITLES: tuple[str, ...] = (
    "Оркестратор",
    "Лог",
    "Рейтинги",
    "Заблокированные",
    "Locked",
    "Стратегии",
    "Whitelist",
    "Пробы",
    "Процессы",
    "Настройки",
)


# Минимальный размер окна: тянется и вниз (фикс бага «залочено по высоте»:
# страницы с несворачиваемыми формами (_SettingsPage min=736x958) задирали
# minimumSizeHint окна до 1502x1002 — пользователь не мог уменьшить окно).
WINDOW_MIN_WIDTH = 680
WINDOW_MIN_HEIGHT = 420


def _wrap_page_scroll(page: QWidget) -> QScrollArea:
    """Оборачивает страницу в скролл: минимум стека не зависит от контента.

    setWidgetResizable(True) — страница раскладывается по ширине области,
    вертикальный ползунок появляется только при нехватке высоты; рамки нет,
    фон прозрачен (тема: QSS QScrollArea#pageScroll).
    """
    scroll = QScrollArea()
    scroll.setObjectName("pageScroll")
    scroll.setWidget(page)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    return scroll


def _repolish(widget: QWidget) -> None:
    """Переприменяет QSS после смены динамического свойства (селекторы [prop])."""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)


def _stub_page(title: str) -> QWidget:
    """Заглушка страницы: центрированный лейбл с названием (контент — след. слайс)."""
    label = QLabel(f"Страница «{title}» — контент подключается (заглушка каркаса)")
    label.setObjectName("pageDesc")
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.addStretch(1)
    layout.addWidget(label)
    layout.addStretch(1)
    return page


class MainWindow(QMainWindow):
    """Каркас окна: sidebar + стек страниц + топбар со статусом движка."""

    # Пользователь просит запустить/остановить движок (решение — в qtui/app.py).
    engine_toggle_requested = Signal()
    # Пользователь просит выход (трей/топбар — один штатный путь выхода).
    app_quit_requested = Signal()
    # Окно скрыто крестиком в трей (разовый balloon — TrayController).
    hidden_to_tray = Signal()

    def __init__(
        self,
        bridge: Any,
        call_service: Callable[..., None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._bridge = bridge
        self._call_service = call_service
        self._phase = "stopped"
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(1180, 760)
        # Окно обязано свободно тянуться (в т.ч. вниз): минимум пинним явно,
        # не доверяем minimumSizeHint стека страниц (см. _wrap_page_scroll).
        self.setMinimumSize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)

        # ---- layout: sidebar слева, справа топбар + стек страниц ----
        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._nav = QListWidget()
        self._nav.setObjectName("sideNav")
        self._nav.setFixedWidth(SIDEBAR_WIDTH)
        self._nav.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        root.addWidget(self._nav)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        topbar = QFrame()
        topbar.setObjectName("topbar")
        top_layout = QHBoxLayout(topbar)
        top_layout.setContentsMargins(12, 8, 12, 8)
        top_layout.setSpacing(10)

        self._pill = QLabel("● Остановлен")
        self._pill.setObjectName("statusPill")
        self._pill.setProperty("pillState", "stopped")
        top_layout.addWidget(self._pill)
        top_layout.addStretch(1)

        self._btn_engine = QPushButton("Запустить движок")
        self._btn_engine.setObjectName("btnEngineToggle")
        self._btn_engine.setProperty("stopMode", False)
        self._btn_engine.clicked.connect(self.engine_toggle_requested)
        top_layout.addWidget(self._btn_engine)

        btn_exit = QPushButton("Выход")
        btn_exit.setObjectName("btnExit")
        btn_exit.clicked.connect(self.app_quit_requested)
        top_layout.addWidget(btn_exit)

        right_layout.addWidget(topbar)

        self._stack = QStackedWidget()
        right_layout.addWidget(self._stack, stretch=1)

        root.addWidget(right, stretch=1)
        self.setCentralWidget(central)

        # ---- страницы: реестр pages (контракт стыка), иначе заглушки ----
        # Каждая страница — в QScrollArea: несворачиваемые формы страниц
        # (_SettingsPage и др.) не должны залочить размер окна.
        for title, page in self._load_pages():
            self._nav.addItem(title)
            self._stack.addWidget(_wrap_page_scroll(page))
        self._nav.currentRowChanged.connect(self._stack.setCurrentIndex)
        if self._nav.count() > 0:
            self._nav.setCurrentRow(0)

    # ---- сборка страниц ----

    def _load_pages(self) -> list[tuple[str, QWidget]]:
        """Страницы через build_pages(bridge, call_service); пусто — заглушки."""
        try:
            from orch.qtui.pages import build_pages

            pages = list(build_pages(self._bridge, self._call_service))
        except Exception as exc:
            print(f"[qtui-window] build_pages упал: {exc!r}", file=sys.stderr, flush=True)
            pages = []
        if not pages:
            print(
                "[qtui-window] страницы недоступны — навигация из заглушек",
                file=sys.stderr,
                flush=True,
            )
            pages = [(title, _stub_page(title)) for title in FALLBACK_PAGE_TITLES]
        return pages

    # ---- статус (bridge.status) ----

    def apply_status(self, data: dict) -> None:
        """Слот bridge.status: пилюля и кнопка движка по phase/running."""
        phase = str(data.get("phase") or "").strip().lower()
        if phase not in ("running", "stopped", "starting", "stopping"):
            phase = "running" if data.get("running") else "stopped"
        self._phase = phase
        if phase == "running":
            pill_text, pill_state = "● Запущен", "running"
            self._set_engine_button("Остановить движок", stop_mode=True, enabled=True)
        elif phase == "starting":
            pill_text, pill_state = "● Запуск…", "transient"
            self._set_engine_button("Запуск…", stop_mode=True, enabled=False)
        elif phase == "stopping":
            pill_text, pill_state = "● Остановка…", "transient"
            self._set_engine_button("Остановка…", stop_mode=False, enabled=False)
        else:
            pill_text, pill_state = "● Остановлен", "stopped"
            self._set_engine_button("Запустить движок", stop_mode=False, enabled=True)
        if self._pill.text() != pill_text:
            self._pill.setText(pill_text)
        self._pill.setProperty("pillState", pill_state)
        _repolish(self._pill)

    def _set_engine_button(self, text: str, *, stop_mode: bool, enabled: bool) -> None:
        if self._btn_engine.text() != text:
            self._btn_engine.setText(text)
        self._btn_engine.setProperty("stopMode", bool(stop_mode))
        self._btn_engine.setEnabled(enabled)
        _repolish(self._btn_engine)

    @property
    def phase(self) -> str:
        """Последняя известная фаза движка (running/stopped/starting/stopping)."""
        return self._phase

    # ---- навигация (публичный доступ для тестов/страниц) ----

    def nav_titles(self) -> list[str]:
        return [self._nav.item(row).text() for row in range(self._nav.count())]

    def current_page_index(self) -> int:
        return self._stack.currentIndex()

    def page_views(self) -> list:
        """Обёртки страниц в стеке (QScrollArea#pageScroll) — для тестов."""
        return [self._stack.widget(index) for index in range(self._stack.count())]

    def switch_page(self, index: int) -> None:
        self._nav.setCurrentRow(index)

    def show_error(self, message: str) -> None:
        """Ошибки воркеров каркаса (движок) — в статус-бар окна, не модально."""
        self.statusBar().showMessage(message, 10000)

    # ---- окно ----

    def show_and_activate(self) -> None:
        """Показать и поднять окно (трей «Открыть», второй экземпляр, watcher)."""
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt-контракт
        """Крестик = свернуть в трей: приложение живёт, движок работает."""
        event.ignore()
        self.hide()
        self.hidden_to_tray.emit()
