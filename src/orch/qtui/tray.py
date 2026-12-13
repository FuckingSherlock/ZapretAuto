# -*- coding: utf-8 -*-
"""Qt-трей приложения: QSystemTrayIcon + QMenu (взамен ctypes-трея infra/tray).

Живёт в UI-потоке вместе с окном. Действия:

- «Открыть» / левый клик по иконке -> show_window_requested (окно показывает
  и активирует MainWindow.show_and_activate — подключено в qtui/app.py);
- «Запустить/Остановить движок» -> toggle_engine_requested (метка обновляется
  по bridge.status из apply_status);
- «Выход» -> app_quit_requested (штатный выход через shutdown-цепочку).

Balloon «приложение свёрнуто в трей» показывается ОДИН раз за запуск
(notify_hidden_once) — после первого скрытия окна крестиком.
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

TOOLTIP_TITLE = "ZapretAuto"
HIDDEN_MESSAGE = "Приложение свёрнуто в трей — движок продолжает работать."


def default_icon_path() -> Path | None:
    """assets/app.ico: в frozen-exe — sys._MEIPASS/assets (см. spec datas),
    в dev — assets/ корня репо (src/orch/qtui/tray.py → parents[3]).

    Перенесена из удалённого ctypes-трея orch.infra.tray (единственный живой
    потребитель пути иконки — этот Qt-трей).
    """
    if getattr(sys, "frozen", False):
        candidate = Path(getattr(sys, "_MEIPASS")) / "assets" / "app.ico"  # type: ignore[attr-defined]
    else:
        candidate = Path(__file__).resolve().parents[3] / "assets" / "app.ico"
    return candidate if candidate.is_file() else None


def default_tray_icon() -> QIcon:
    """Иконка трея: assets/app.ico, иначе пустая."""
    try:
        path = default_icon_path()
        if path is not None and path.is_file():
            return QIcon(str(path))
        print(f"[qtui-tray] иконка не найдена: {path}", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"[qtui-tray] путь иконки недоступен ({exc!r})", file=sys.stderr, flush=True)
    return QIcon()


class TrayController(QObject):
    """Иконка в трее с меню; вся логика — через сигналы (нет вызовов сервиса)."""

    show_window_requested = Signal()
    toggle_engine_requested = Signal()
    app_quit_requested = Signal()

    def __init__(self, icon: QIcon | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._running = False
        self._hidden_notified = False
        self._menu = QMenu()
        self._act_open = QAction("Открыть", self._menu)
        self._act_toggle = QAction("Запустить движок", self._menu)
        self._act_exit = QAction("Выход", self._menu)
        self._menu.addAction(self._act_open)
        self._menu.addSeparator()
        self._menu.addAction(self._act_toggle)
        self._menu.addSeparator()
        self._menu.addAction(self._act_exit)

        self._tray = QSystemTrayIcon(icon if icon is not None else default_tray_icon(), self)
        self._tray.setContextMenu(self._menu)
        self._tray.setToolTip(TOOLTIP_TITLE)

        # ЛКМ по иконке — то же, что «Открыть» (Trigger = одиночный левый клик).
        self._tray.activated.connect(self._on_activated)
        self._act_open.triggered.connect(self.show_window_requested)
        self._act_toggle.triggered.connect(self.toggle_engine_requested)
        self._act_exit.triggered.connect(self.app_quit_requested)

    # ---- видимость ----

    def show(self) -> None:
        """Показывает иконку; в средах без трея — тихо, с логом."""
        try:
            self._tray.show()
            if not QSystemTrayIcon.isSystemTrayAvailable():
                print(
                    "[qtui-tray] системный трей недоступен (окно = единственный UI)",
                    file=sys.stderr,
                    flush=True,
                )
        except Exception as exc:
            print(f"[qtui-tray] show упал: {exc!r}", file=sys.stderr, flush=True)

    def hide(self) -> None:
        """Убирает иконку (выход: до os._exit, чтобы не осталась висеть)."""
        try:
            self._tray.hide()
        except Exception as exc:
            print(f"[qtui-tray] hide упал: {exc!r}", file=sys.stderr, flush=True)

    # ---- статус (bridge.status) ----

    def apply_status(self, data: dict) -> None:
        """Обновляет метку «Запустить/Остановить» и tooltip по статусу."""
        running = bool(data.get("running"))
        self._running = running
        self._act_toggle.setText("Остановить движок" if running else "Запустить движок")
        self._tray.setToolTip(f"{TOOLTIP_TITLE} — движок {'запущен' if running else 'остановлен'}")

    @property
    def running(self) -> bool:
        """Последняя известная метка статуса движка (для диагностики/тестов)."""
        return self._running

    # ---- balloon ----

    def notify_hidden_once(self) -> None:
        """Разовое уведомление «приложение в трее» после скрытия окна."""
        if self._hidden_notified:
            return
        self._hidden_notified = True
        if not self._tray.isVisible():
            return  # показывать нечего: трей недоступен в этой среде
        try:
            self._tray.showMessage(
                TOOLTIP_TITLE,
                HIDDEN_MESSAGE,
                QSystemTrayIcon.MessageIcon.Information,
                5000,
            )
        except Exception as exc:
            print(f"[qtui-tray] balloon не показан: {exc!r}", file=sys.stderr, flush=True)

    # ---- internals ----

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_window_requested.emit()
