"""Single-instance guard приложения: именованное событие и его release.

Грабли, которые проверяет файл:
- второй вызов acquire_single_instance() обязан увидеть ERROR_ALREADY_EXISTS
  и вернуться False;
- ложное срабатывание guard'а на чистой системе (мусорный GetLastError из
  ctypes.windll) — регресс «приложение уже запущено» при пустом старте;
- после закрытия хэндла событие освобождается (повторный старт возможен).
"""

import os
import uuid

from orch import app as app_module
from orch.infra import winapi


def _unique_event_name() -> str:
    # Уникальное имя: живой экземпляр приложения (или параллельный прогон
    # suite) не должен влиять на результат.
    return f"Local\\ZapretOrchestratorSingleInstance-test-{uuid.uuid4().hex}"


def _release_stored_handle() -> None:
    handle = getattr(app_module, "_single_instance_handle", None)
    if handle:
        winapi.close_handle(handle)
    app_module._single_instance_handle = None


def test_single_instance_lifecycle(monkeypatch):
    monkeypatch.setattr(app_module, "SINGLE_INSTANCE_EVENT_NAME", _unique_event_name())

    assert app_module.acquire_single_instance() is True
    try:
        # Второй «экземпляр»: событие существует → отказ; хэндл первого не тронут.
        assert app_module.acquire_single_instance() is False
        # notify: сигнал «подними окно» доходит до события первого экземпляра;
        # сам первый экземпляр реагирует через Qt-хаб (gui_signals().
        # show_window_requested), а не поиском/фокусом чужого окна (схема
        # внешнего браузера удалена).
        assert winapi.notify_running_instance(app_module.SINGLE_INSTANCE_EVENT_NAME) is True
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # до импортов QtWidgets

        from orch.qtui.app import gui_signals

        shown: list = []
        gui_signals().show_window_requested.connect(lambda: shown.append(1))
        gui_signals().show_window_requested.emit()  # эмит из чужого треда безопасен
        assert shown == [1], "сигнал «покажи окно» не доставлен подписчику"
    finally:
        _release_stored_handle()

    # После release событие свободно — следующий старт должен пройти.
    assert app_module.acquire_single_instance() is True
    _release_stored_handle()

    # _acquire_becoming_first: предыдущий мёртв → True мгновенно;
    # живой держатель → False после истечения окна ожидания.
    assert app_module._acquire_becoming_first(wait_seconds=0.0) is True
    _release_stored_handle()
    assert app_module.acquire_single_instance() is True
    try:
        assert app_module._acquire_becoming_first(wait_seconds=0.5) is False
    finally:
        _release_stored_handle()
