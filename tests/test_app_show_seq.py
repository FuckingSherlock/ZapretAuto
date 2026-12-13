"""Синтетика show-seq: «второй запуск exe» → показать окно Electron-оболочки.

Без Qt, без uvicorn-сервера (TestClient in-memory), без named event:
watcher не гоняется — проверяется выделенная _notify_show_request (инкремент
+ ветвление по режиму GUI), маршрут GET /api/app/show-seq и связка
«счётчик вырос → эндпоинт это видит».
"""

from __future__ import annotations

import sys
import types

import pytest
from fastapi.testclient import TestClient

from orch.service.api import create_app
from orch.service.commands import OrchestraService
from orch.service.events import EventBus

from conftest import StubRunner


@pytest.fixture()
def service(monkeypatch) -> OrchestraService:
    """Сервис на StubRunner: /api/app/show-seq сервис-слой не трогает,
    но create_app собирает приложение целиком — runner должен быть стабом."""
    svc = OrchestraService(event_bus=EventBus())
    monkeypatch.setattr(svc, "ensure_runner", lambda: StubRunner())
    return svc


def _client(service: OrchestraService, on_show_seq=None, on_show_request=None) -> TestClient:
    # base_url обязателен: Host-guard принимает только localhost/127.0.0.1/::1,
    # дефолтный base_url TestClient даёт Host: testserver → 403.
    return TestClient(
        create_app(service, on_show_seq=on_show_seq, on_show_request=on_show_request),
        base_url="http://127.0.0.1",
    )


# ============================================================================
# Маршрут GET /api/app/show-seq
# ============================================================================


class TestShowSeqRoute:
    def test_with_callback(self, service):
        response = _client(service, on_show_seq=lambda: 7).get("/api/app/show-seq")
        assert response.status_code == 200
        assert response.json() == {"seq": 7}

    def test_without_callback_returns_zero(self, service):
        """Без колбэка — постоянный 0 (не 404): опрашивающая оболочка не должна падать."""
        response = _client(service).get("/api/app/show-seq")
        assert response.status_code == 200
        assert response.json() == {"seq": 0}

    def test_counter_growth_visible_through_route(self, service, monkeypatch):
        """Связка watcher → эндпоинт: инкремент _notify_show_request виден в /api/app/show-seq."""
        from orch import app as app_mod

        monkeypatch.setattr(app_mod, "_SHOW_SEQ_REF", [0])
        monkeypatch.setitem(
            sys.modules, "orch.qtui.app", _fake_qtui_module(_raising_gui_signals())
        )
        client = _client(service, on_show_seq=lambda: app_mod._SHOW_SEQ_REF[0])

        before = client.get("/api/app/show-seq").json()["seq"]
        app_mod._notify_show_request("electron")
        after = client.get("/api/app/show-seq").json()["seq"]

        assert (before, after) == (0, 1)


# ============================================================================
# _notify_show_request: инкремент + ветвление по режиму GUI
# ============================================================================


def _raising_gui_signals():
    def _unexpected():
        raise AssertionError("gui_signals() не должен вызываться вне qt-режима")

    return _unexpected


def _fake_qtui_module(gui_signals_factory) -> types.ModuleType:
    """Фейк orch.qtui.app: gui_signals — переданная фабрика. Реальный Qt не импортируется."""
    module = types.ModuleType("orch.qtui.app")
    module.gui_signals = gui_signals_factory
    return module


class TestNotifyShowRequest:
    @pytest.mark.parametrize("shell", ["electron", "none"])
    def test_non_qt_only_increments_counter(self, shell, monkeypatch):
        """electron/none: счётчик растёт, Qt-хаб не дёргается (фейк бросает при вызове)."""
        from orch import app as app_mod

        monkeypatch.setattr(app_mod, "_SHOW_SEQ_REF", [0])
        fake = _fake_qtui_module(_raising_gui_signals())
        monkeypatch.delitem(sys.modules, "orch.qtui.app", raising=False)
        monkeypatch.setitem(sys.modules, "orch.qtui.app", fake)

        seq = app_mod._notify_show_request(shell)

        assert seq == 1
        assert app_mod._SHOW_SEQ_REF[0] == 1
        # реальный import не случился: модуль в кэше — по-прежнему наш фейк
        assert sys.modules["orch.qtui.app"] is fake

    def test_qt_emits_signal(self, monkeypatch):
        """qt: счётчик растёт И gui_signals().show_window_requested.emit() вызывается."""
        from orch import app as app_mod

        monkeypatch.setattr(app_mod, "_SHOW_SEQ_REF", [5])
        emits: list = []

        class _FakeSignal:
            def emit(self) -> None:
                emits.append(1)

        class _FakeHub:
            def __init__(self) -> None:
                self.show_window_requested = _FakeSignal()

        hub = _FakeHub()
        monkeypatch.setitem(sys.modules, "orch.qtui.app", _fake_qtui_module(lambda: hub))

        seq = app_mod._notify_show_request("qt")

        assert seq == 6
        assert app_mod._SHOW_SEQ_REF[0] == 6
        assert emits == [1]


# ============================================================================
# Маршрут POST /api/app/show
# ============================================================================


class TestShowPostRoute:
    def test_with_callback_seq_grows_and_callback_called_once_per_post(self, service):
        """Два POST подряд: seq растёт на 1 (n, n+1), колбэк зовётся ровно по разу на POST."""
        calls: list[int] = []
        counter = [41]

        def on_show_request() -> int:
            counter[0] += 1
            calls.append(counter[0])
            return counter[0]

        client = _client(service, on_show_request=on_show_request)

        first = client.post("/api/app/show")
        second = client.post("/api/app/show")

        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json() == {"seq": 42}
        assert second.json() == {"seq": 43}
        assert calls == [42, 43]

    def test_without_callback_returns_zero(self, service):
        """Без колбэка — 200 и постоянный 0 (не 404/400): второй экземпляр не должен падать."""
        client = _client(service)

        for _ in range(2):
            response = client.post("/api/app/show")
            assert response.status_code == 200
            assert response.json() == {"seq": 0}

    def test_post_then_get_show_seq_sees_new_value(self, service, monkeypatch):
        """Связка как в реальном app.py: оба колбэка на общем счётчике _SHOW_SEQ_REF —
        POST /api/app/show → следующий GET /api/app/show-seq видит новое значение."""
        from orch import app as app_mod

        monkeypatch.setattr(app_mod, "_SHOW_SEQ_REF", [0])
        # фейк qtui с бросающей фабрикой: в electron-режиме Qt не должен дёргаться вообще
        monkeypatch.setitem(
            sys.modules, "orch.qtui.app", _fake_qtui_module(_raising_gui_signals())
        )
        client = _client(
            service,
            on_show_seq=lambda: app_mod._SHOW_SEQ_REF[0],
            on_show_request=lambda: app_mod._notify_show_request("electron"),
        )

        assert client.get("/api/app/show-seq").json() == {"seq": 0}

        posted = client.post("/api/app/show")
        assert posted.status_code == 200
        assert posted.json() == {"seq": 1}
        assert client.get("/api/app/show-seq").json() == {"seq": 1}

        again = client.post("/api/app/show")
        assert again.status_code == 200
        assert again.json() == {"seq": 2}
        assert client.get("/api/app/show-seq").json() == {"seq": 2}
