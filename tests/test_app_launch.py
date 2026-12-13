"""Запуск приложения: точка входа — нативный Qt-GUI (orch.qtui).

Прежний стек «внешнее окно Edge/Chrome --app + ctypes-трей» удалён из
src/orch/app.py: каркас собирает orch.qtui.run_gui (QApplication +
MainWindow + TrayController + EventBusBridge). Тесты закрепляют контракт:

- app.py не импортирует webview, pywebview выпилен из зависимостей;
- WINDOW_TITLE == <title> статической страницы: заголовок окна = заголовок
  страницы (общая история с веб-UI);
- main() зовёт run_gui() и НЕ зовёт browser-lifecycle (функций больше нет
  вовсе — регрессия против случайного возвращения);
- _request_exit/_foreground_watcher ходят в Qt через gui_signals()-хаб
  (queued-доставка в UI-поток из чужих тредов);
- /api/app/exit: без колбэка — 400, с колбэком — 200 {ok:true} и колбэк
  вызван после ответа;
- _wait_http_ready: True на живом HTTP-сервере, False на мёртвом порту.
"""

from __future__ import annotations

import ast
import http.server
import os
import re
import socket
import sys
import threading
import time
import types

import pytest
from fastapi.testclient import TestClient

import orch.app as app_module
from orch.service.api import create_app
from orch.service.commands import OrchestraService
from orch.service.events import EventBus

from conftest import REPO_ROOT, SRC_DIR, StubRunner

APP_PY = SRC_DIR / "orch" / "app.py"


@pytest.fixture()
def service(monkeypatch) -> OrchestraService:
    svc = OrchestraService(event_bus=EventBus())
    monkeypatch.setattr(svc, "ensure_runner", lambda: StubRunner())
    monkeypatch.setattr(svc, "start", lambda: None)
    return svc


# ─────────────────────────────────────────────────────────────────────────
# Без встроенного браузера
# ─────────────────────────────────────────────────────────────────────────


class TestNoEmbeddedBrowser:
    def test_app_py_does_not_import_webview(self):
        src = APP_PY.read_text(encoding="utf-8")
        assert not re.search(r"^\s*import webview\b", src, re.MULTILINE)
        assert not re.search(r"^\s*from webview\b", src, re.MULTILINE)

    def test_pywebview_removed_from_dependencies(self):
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        assert "pywebview" not in pyproject

    def test_spec_has_no_webview_hiddenimports(self):
        spec = (REPO_ROOT / "ZapretOrchestrator.spec").read_text(encoding="utf-8")
        assert "webview" not in spec

    def test_window_title_matches_page_title(self):
        # Заголовок окна --app-браузера = <title> страницы; фокус/закрытие
        # окна приложения по заголовку живут на этом совпадении.
        html = (SRC_DIR / "orch" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
        match = re.search(r"<title>(.*?)</title>", html)
        assert match, "нет <title> в index.html"
        assert match.group(1) == app_module.WINDOW_TITLE


# ─────────────────────────────────────────────────────────────────────────
# /api/app/exit
# ─────────────────────────────────────────────────────────────────────────


class TestAppExitEndpoint:
    def test_exit_without_callback_returns_400(self, service):
        client = TestClient(create_app(service), base_url="http://127.0.0.1")
        response = client.post("/api/app/exit")
        assert response.status_code == 400
        assert response.json()["ok"] is False

    def test_exit_with_callback_returns_ok_and_calls_it(self, service):
        called = threading.Event()
        # колбэк получает reason (позиционно) — принимаем любые аргументы
        client = TestClient(
            create_app(service, on_exit=lambda *a, **k: called.set()),
            base_url="http://127.0.0.1",
        )
        response = client.post("/api/app/exit")
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        # колбэк в фоне (Timer 0.2 c) — даём ему время
        assert called.wait(timeout=2.0), "колбэк выхода не был вызван"

    def test_exit_callback_receives_reason_with_client_and_ua(self, service):
        """Инструментация выхода: reason содержит источник запроса (client + UA)."""
        reasons: list = []

        def on_exit(reason: str = "unspecified") -> None:
            reasons.append(reason)

        client = TestClient(create_app(service, on_exit=on_exit), base_url="http://127.0.0.1")
        response = client.post("/api/app/exit", headers={"User-Agent": "orch-pytest/1.0"})
        assert response.status_code == 200
        deadline = time.monotonic() + 2.0
        while not reasons and time.monotonic() < deadline:
            time.sleep(0.05)
        assert reasons, "колбэк выхода не был вызван"
        assert reasons[0].startswith("api:/api/app/exit client="), reasons[0]
        assert "orch-pytest/1.0" in reasons[0], reasons[0]

    def test_request_exit_logs_reason_and_sets_exit(self, monkeypatch, capsys):
        """_request_exit(reason) логирует причину со стеком и ставит событие выхода."""
        exit_event = threading.Event()
        monkeypatch.setattr(app_module, "_exit_requested", exit_event)
        monkeypatch.setattr(app_module, "_EXIT_REASON_REF", ["unspecified"])

        app_module._request_exit("tray:Выход")

        captured = capsys.readouterr()
        assert exit_event.is_set()
        assert "APP EXIT: reason=tray:Выход" in captured.err
        assert "stack=" in captured.err
        assert app_module._EXIT_REASON_REF[0] == "tray:Выход"


class TestAppHeartbeatEndpoint:
    def test_heartbeat_always_returns_ok(self, service):
        # heartbeat живёт и без колбэка (dev-запуск): это просто живость страницы
        client = TestClient(create_app(service), base_url="http://127.0.0.1")
        response = client.post("/api/app/heartbeat")
        assert response.status_code == 200
        assert response.json() == {"ok": True}

    def test_heartbeat_calls_callback(self, service):
        called = threading.Event()
        client = TestClient(
            create_app(service, on_heartbeat=called.set), base_url="http://127.0.0.1"
        )
        response = client.post("/api/app/heartbeat")
        assert response.status_code == 200
        assert called.wait(timeout=2.0), "колбэк heartbeat не был вызван"


# ─────────────────────────────────────────────────────────────────────────
# Ожидание готовности API
# ─────────────────────────────────────────────────────────────────────────


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - API http.server
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # тишина в выводе тестов
        pass


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestWaitHttpReady:
    def test_true_on_live_server(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), _OkHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            assert app_module._wait_http_ready(url, timeout_seconds=5.0)
        finally:
            server.shutdown()

    def test_true_on_http_error_response(self):
        # любой HTTP-ответ (даже 404) означает «сервер поднялся»
        class _NotFound(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - API http.server
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), _NotFound)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/missing"
            assert app_module._wait_http_ready(url, timeout_seconds=5.0)
        finally:
            server.shutdown()

    def test_false_on_dead_port(self):
        port = _free_port()  # сокет закрыт: никто не слушает
        assert not app_module._wait_http_ready(f"http://127.0.0.1:{port}/", timeout_seconds=1.5)

    # ── _http_alive: «первый жив» для single-instance (api_port) ──────────

    def test_http_alive_true_on_live_server(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), _OkHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            assert app_module._http_alive(url) is True
        finally:
            server.shutdown()

    def test_http_alive_true_on_http_error_response(self):
        # любой HTTP-статус означает «сервер жив» (HTTPError → True)
        class _NotFound(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - API http.server
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), _NotFound)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/missing"
            assert app_module._http_alive(url) is True
        finally:
            server.shutdown()

    def test_http_alive_false_on_closed_port(self):
        # порт 1: мгновенный ConnectionRefused на Windows (urllib timeout 1 c не ждёт)
        assert app_module._http_alive("http://127.0.0.1:1/") is False


# ─────────────────────────────────────────────────────────────────────────
# winapi.find_window_by_title: единственная оконная функция, оставшаяся в
# winapi (живой потребитель — scripts/live_cycle_probe.py: окно приложения
# по заголовку; Qt-окно носит тот же WINDOW_TITLE).
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.skipif(os.name != "nt", reason="окна только на Windows")
class TestFindWindowByTitle:
    def test_missing_title_returns_none(self):
        from orch.infra import winapi

        assert winapi.find_window_by_title("Нет такого окна 0xdeadbeef-orch-test") is None


# ─────────────────────────────────────────────────────────────────────────
# Точка входа — Qt-GUI (orch.qtui.run_gui)
# ─────────────────────────────────────────────────────────────────────────


class TestQtEntryPoint:
    """main() собирает Qt-каркас; browser-lifecycle удалён из файла вовсе.

    Регрессия против возвращения браузерной схемы: main() обязан идти
    через run_gui() и не звать ни одну из прежних lifecycle-функций
    (их больше нет в модуле — упоминание в main() сломало бы NameError).
    """

    _BROWSER_LIFECYCLE_CALLS = (
        "_launch_app_window(",
        "_run_window_lifecycle(",
        "_make_tray(",
        "_browser_profile(",
        "_kill_leftover_profile_browsers(",
        "_discover_app_hwnd(",
        "_ensure_tray_alive(",
    )

    @staticmethod
    def _main_fn() -> ast.FunctionDef:
        tree = ast.parse(APP_PY.read_text(encoding="utf-8"), filename=str(APP_PY))
        return next(
            node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
        )

    def test_main_calls_run_gui_with_gui_flag(self):
        main_src = ast.unparse(self._main_fn())
        assert "run_gui(" in main_src, "main() должен запускать Qt-GUI через run_gui()"
        assert "gui_enabled" in main_src, "main() должен читать [gui] enabled из конфига"
        assert "stop_uvicorn" in main_src, "выход обязан мягко останавливать uvicorn-тред"

    def test_main_does_not_call_browser_lifecycle(self):
        main_src = ast.unparse(self._main_fn())
        for banned in self._BROWSER_LIFECYCLE_CALLS:
            assert banned not in main_src, f"main() больше не зовёт {banned[:-1]})"

    def test_browser_lifecycle_functions_removed_from_module(self):
        # Чистка мёртвого кода после перехода на Qt: прежние
        # browser-lifecycle-функции в модуле больше не определены.
        tree = ast.parse(APP_PY.read_text(encoding="utf-8"), filename=str(APP_PY))
        functions = {
            node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert not (
            {
                "_launch_app_window",
                "_run_window_lifecycle",
                "_make_tray",
                "_browser_profile",
                "_kill_leftover_profile_browsers",
                "_discover_app_hwnd",
                "_ensure_tray_alive",
                "_tray_toggle_engine",
            }
            & functions
        ), "browser-lifecycle не должен возвращаться в orch.app"

    def test_request_exit_routes_to_qt_hub(self):
        # Штатный выход из чужих тредов (/api/app/exit) — Qt-сигнал хаба:
        # queued-доставка в UI-поток, _begin_shutdown гасит сервис в воркере.
        src = APP_PY.read_text(encoding="utf-8")
        assert "gui_signals().quit_requested.emit" in src

    def test_foreground_watcher_only_emits_show_signal(self):
        # Watcher второго экземпляра: никакого discovery/поднимания окон —
        # только вызов _notify_show_request (инкремент seq + эмит Qt-сигнала
        # в _notify_show_request при shell == "qt", не в самом watcher'е).
        tree = ast.parse(APP_PY.read_text(encoding="utf-8"), filename=str(APP_PY))
        fn = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_foreground_watcher"
        )
        body_src = ast.unparse(fn)
        assert "_notify_show_request(" in body_src
        assert "show_window_requested.emit" not in body_src
        assert "_raise_app_window" not in body_src
        assert "_open_app_window" not in body_src
        assert "_discover_app_hwnd" not in body_src

    def _install_fake_qtui(self, monkeypatch, hub) -> types.ModuleType:
        """Фейк orch.qtui.app в sys.modules (как tests/test_app_show_seq.py):
        gui_signals() возвращает переданный хаб; реальный Qt не импортируется."""

        def _factory():
            return hub

        module = types.ModuleType("orch.qtui.app")
        module.gui_signals = _factory
        monkeypatch.delitem(sys.modules, "orch.qtui.app", raising=False)
        monkeypatch.setitem(sys.modules, "orch.qtui.app", module)
        return module

    def test_notify_show_request_qt_emits_signal(self, monkeypatch):
        """(b) _notify_show_request("qt"): счётчик растёт И эмитится
        gui_signals().show_window_requested — Qt-хаб каркаса."""
        from orch import app as app_mod

        monkeypatch.setattr(app_mod, "_SHOW_SEQ_REF", [0])
        emits: list = []

        class _FakeSignal:
            def emit(self) -> None:
                emits.append(1)

        class _FakeHub:
            def __init__(self) -> None:
                self.show_window_requested = _FakeSignal()

        fake = self._install_fake_qtui(monkeypatch, _FakeHub())

        seq = app_mod._notify_show_request("qt")

        assert seq == 1
        assert app_mod._SHOW_SEQ_REF[0] == 1
        assert emits == [1], "qt-режим обязан эмитить show_window_requested"
        # реальный import не случился: в кэше — по-прежнему наш фейк
        assert sys.modules["orch.qtui.app"] is fake

    def test_notify_show_request_electron_does_not_emit(self, monkeypatch):
        """(c) _notify_show_request("electron"): только инкремент счётчика,
        Qt-хаб не дёргается (окно поднимает сама оболочка по show-seq)."""
        from orch import app as app_mod

        monkeypatch.setattr(app_mod, "_SHOW_SEQ_REF", [0])
        emits: list = []

        class _FakeSignal:
            def emit(self) -> None:
                emits.append(1)

        class _FakeHub:
            def __init__(self) -> None:
                self.show_window_requested = _FakeSignal()

        self._install_fake_qtui(monkeypatch, _FakeHub())

        seq = app_mod._notify_show_request("electron")

        assert seq == 1
        assert app_mod._SHOW_SEQ_REF[0] == 1
        assert emits == [], "electron-режим не должен эмитить show_window_requested"

    def test_heartbeat_endpoint_kept(self):
        # /api/app/heartbeat остаётся (телеметрия страницы UI).
        src = APP_PY.read_text(encoding="utf-8")
        assert "_request_heartbeat" in src
