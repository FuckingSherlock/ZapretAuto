# -*- coding: utf-8 -*-
"""Точка сборки Qt-GUI: QApplication, тёмная тема, окно, трей, exec().

run_gui(app_url) вызывается из main() orch.app ПОСЛЕ старта uvicorn:

- QApplication + theme.qss (тёмная тема, палитра веб-UI styles.css);
- EventBusBridge подписан на singleton-шину orch.service.events.bus;
- MainWindow + TrayController; страницы — через orch.qtui.pages.build_pages
  (контракт стыка: bridge + call_service, фундамент модули страниц не
  импортирует);
- exec() живёт до штатного выхода (трей «Выход» / топбар / /api/app/exit).

Штатный выход — все пути сходятся в _begin_shutdown: service.shutdown() в
воркере QThreadPool (не блокируя UI) -> стоп uvicorn (хук stop_uvicorn) ->
tray.hide() -> app.quit(). Финальный os._exit(0) делает main() orch.app,
когда exec() вернулся (мгновенное освобождение single-instance события).

Хаб gui_signals() — потокобезопасный вход из чужих тредов: watcher второго
экземпляра (orch.app._foreground_watcher) и /api/app/exit зовут
gui_signals().show_window_requested / .quit_requested. Эмитить Qt-сигнал
QObject'а из чужого треда безопасно: доставка в UI-поток queued
(получатели подключались из UI-потока).

app_url сохранён в сигнатуре для совместимости точки входа (URL «пульта»
будущего удалённого UI); сам Qt-интерфейс по HTTP не ходит.
"""
from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from orch.qtui.bridge import EventBusBridge
from orch.qtui.tray import TrayController
from orch.qtui.window import MainWindow
from orch.qtui.workers import make_call_service

def theme_qss_path() -> Path:
    """Путь theme.qss: в frozen-exe — <sys._MEIPASS>/orch/qtui/theme.qss
    (datas в ZapretOrchestrator.spec; тот же паттерн, что
    orch.service.api._static_dir), в dev — рядом с этим модулем."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "orch" / "qtui" / "theme.qss"  # type: ignore[attr-defined]
    return Path(__file__).with_name("theme.qss")

# Страховка от зависшего shutdown: колбэк воркера не пришёл — quit всё равно.
_FORCE_QUIT_AFTER_MS = 10_000


def _stderr_log(message: str) -> None:
    """Диагностика каркаса: stderr (orch-stderr.log в windowed-exe), не роняя GUI."""
    try:
        print(f"[qtui] {message}", file=sys.stderr, flush=True)
    except Exception:
        pass


def load_theme(app: QApplication) -> None:
    """Тёмный QSS из theme.qss (см. theme_qss_path); нет файла — фон-минимум."""
    try:
        app.setStyleSheet(theme_qss_path().read_text(encoding="utf-8"))
    except OSError as exc:
        _stderr_log(f"theme.qss недоступен ({exc!r}) — фон-тема")
        app.setStyleSheet("QWidget { background: #1c1c1e; color: #e9e9ec; }")


class GuiSignals(QObject):
    """Сигнальный хаб каркаса (эмитить можно из любого треда)."""

    # Второй экземпляр/watcher просит показать окно.
    show_window_requested = Signal()
    # Штатный выход (reason — источник: api/tray/window/...).
    quit_requested = Signal(str)


# Ленивый singleton-хаб: создаётся при первом обращении (обычно UI-поток).
_gui_signals_ref: list[GuiSignals | None] = [None]
_gui_signals_lock = threading.Lock()


def gui_signals() -> GuiSignals:
    """Хаб каркаса (создаётся потокобезопасно при первом обращении)."""
    with _gui_signals_lock:
        if _gui_signals_ref[0] is None:
            _gui_signals_ref[0] = GuiSignals()
        return _gui_signals_ref[0]


@dataclass
class GuiBundle:
    """Собранный каркас (для run_gui и headless-смоука без exec())."""

    app: QApplication
    hub: GuiSignals
    bridge: EventBusBridge
    call_service: Callable[..., None]
    window: MainWindow
    tray: TrayController


def _resolve_service(service: Any = None) -> Any:
    """Сервис каркаса: передан (тесты) или singleton get_service()."""
    if service is not None:
        return service
    from orch.service.commands import get_service

    return get_service()


def build_gui(
    app_url: str,
    *,
    stop_uvicorn: Callable[[], None] | None = None,
    show_window: bool = True,
    bus: Any = None,
    service: Any = None,
) -> GuiBundle:
    """Собирает каркас БЕЗ exec(): QApplication, тема, bridge, окно, трей, связи."""
    if bus is None:
        from orch.service.events import bus as default_bus

        bus = default_bus

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("Zapret Orchestrator")
    app.setOrganizationName("ZapretOwnDev")
    # Окно в трее: закрытие последнего окна НЕ гасит приложение.
    app.setQuitOnLastWindowClosed(False)
    load_theme(app)

    hub = gui_signals()
    bridge = EventBusBridge()
    bridge.subscribe(bus)
    call_service = make_call_service()
    window = MainWindow(bridge, call_service)
    tray = TrayController()

    # Показ окна: трей «Открыть»/ЛКМ, второй экземпляр (watcher) — один слот.
    tray.show_window_requested.connect(window.show_and_activate)
    hub.show_window_requested.connect(window.show_and_activate)
    # Крестик окна -> разовый balloon «приложение в трее».
    window.hidden_to_tray.connect(tray.notify_hidden_once)

    # Статус -> топбар окна + метка трея; движок трогаем только через воркеров.
    bridge.status.connect(window.apply_status)
    bridge.status.connect(tray.apply_status)

    svc = service  # реальный get_service() берём лениво внутри воркеров/опций

    def _toggle_engine() -> None:
        """Трей/топбар «Запустить/Остановить»: op в пуле, ошибки — в статус-бар."""
        phase = window.phase
        if phase in ("starting", "stopping"):
            _stderr_log(f"engine toggle пропущен: фаза {phase} (операция уже в полёте)")
            return
        resolved = _resolve_service(svc)
        op = resolved.engine_stop if phase == "running" else resolved.engine_start
        call_service(op, lambda _result: None, window.show_error)

    window.engine_toggle_requested.connect(_toggle_engine)
    tray.toggle_engine_requested.connect(_toggle_engine)

    def _fetch_initial_status() -> None:
        """Начальный статус: читаем сервис в воркере (UI не блокируется)."""
        resolved = _resolve_service(svc)

        def _on_status(data: Any) -> None:
            window.apply_status(data)
            tray.apply_status(data)

        call_service(resolved.status, _on_status, lambda tb: _stderr_log(f"начальный статус не прочитан:\n{tb}"))

    _fetch_initial_status()

    # ---- штатный выход: shutdown в воркере -> стоп uvicorn -> tray.hide -> quit ----
    shutdown_state = {"begun": False}

    def _begin_shutdown(reason: str = "unspecified") -> None:
        if shutdown_state["begun"]:
            return
        shutdown_state["begun"] = True
        _stderr_log(f"QT EXIT: begin shutdown, reason={reason}")
        # Страховка: shutdown завис — quit всё равно (хвост добьёт os._exit).
        QTimer.singleShot(_FORCE_QUIT_AFTER_MS, app.quit)

        def _op() -> None:
            _resolve_service(svc).shutdown()

        def _after(_payload: Any = None) -> None:
            bridge.close()
            tray.hide()
            if stop_uvicorn is not None:
                try:
                    stop_uvicorn()
                except Exception as exc:
                    _stderr_log(f"стоп uvicorn не отработал: {exc!r}")
            app.quit()

        call_service(_op, _after, _after)

    tray.app_quit_requested.connect(lambda: _begin_shutdown("tray:Выход"))
    window.app_quit_requested.connect(lambda: _begin_shutdown("window:Выход"))
    hub.quit_requested.connect(_begin_shutdown)

    if show_window:
        window.show()
    tray.show()
    return GuiBundle(
        app=app,
        hub=hub,
        bridge=bridge,
        call_service=call_service,
        window=window,
        tray=tray,
    )


def run_gui(
    app_url: str,
    *,
    stop_uvicorn: Callable[[], None] | None = None,
    show_window: bool = True,
    bus: Any = None,
    service: Any = None,
) -> int:
    """Собирает каркас (build_gui) и держит exec() до штатного выхода."""
    bundle = build_gui(
        app_url,
        stop_uvicorn=stop_uvicorn,
        show_window=show_window,
        bus=bus,
        service=service,
    )
    return bundle.app.exec()
