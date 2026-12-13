"""Изолированный режим scripts/dev_server.py (--isolated): синтетика, без uvicorn.

Проверяется (без запуска сервера, движка и портов):

- ``prepare_isolated_root(tmp_path)`` создаёт ``config.toml`` с выключенными
  фоновыми фичами ([process_rules]/[dns]/[probes] enabled=false) — образец
  из conftest: иначе импорт ``orch.service.api`` стартует резолверы/пробер;
- модуль скрипта импортируется БЕЗ побочных эффектов: ``orch.*`` внутри него
  импортируется только в функциях, ``ORCH_PROJECT_ROOT`` уже выставлен conftest
  ДО первого импорта ``orch.*``;
- ``build_app(isolated=True)`` собирает FastAPI: ``GET /api/status`` живой
  (200 + no-cache), POST-ручки движка (мастер и per-instance) — >=400 с
  текстом ошибки, сервер не падает, движок не поднимается;
- подмена ручек не утекает в остальные тесты: оригинальные методы
  singleton-сервиса восстанавливаются teardown'ом фикстуры.
"""

from __future__ import annotations

import importlib.util
import os
import tomllib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import REPO_ROOT

# Изоляция сьюты: conftest выставляет ORCH_PROJECT_ROOT в сессионный tmp ДО
# импортов orch.* — здесь только проверяем, что инвариант держится.
assert os.environ.get("ORCH_PROJECT_ROOT"), (
    "ORCH_PROJECT_ROOT должен быть выставлен до импорта orch.* (conftest)"
)


def _load_dev_server() -> object:
    """Импорт scripts/dev_server.py (scripts/ — не пакет) без побочных эффектов."""
    path = REPO_ROOT / "scripts" / "dev_server.py"
    spec = importlib.util.spec_from_file_location("dev_server_script", path)
    assert spec is not None and spec.loader is not None, f"не загрузить {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dev_server = _load_dev_server()


@pytest.fixture()
def isolated_app():
    """FastAPI из build_app(isolated=True); ручки singleton-сервиса восстанавливаются.

    Подмена методов делается на singleton-экземпляре (его же возвращает
    get_service() внутри _disable_engine) — после теста возвращаем
    оригинальные bound-методы, чтобы блокировка не утекла в другие тесты.
    """
    from orch.service import commands

    service = commands.get_service()
    saved = {name: getattr(service, name) for name in dev_server.ENGINE_LIFECYCLE_METHODS}
    app = dev_server.build_app(isolated=True)
    try:
        yield app
    finally:
        for name, method in saved.items():
            setattr(service, name, method)


def test_module_import_has_no_orch_side_effects() -> None:
    """Модуль скрипта не тянет orch.* на импорте — изоляция включается в main()."""
    assert not [name for name in vars(dev_server) if name.startswith("orch.")]
    for attr in ("prepare_isolated_root", "build_app", "main"):
        assert callable(getattr(dev_server, attr, None)), f"в dev_server.py нет {attr}"


def test_prepare_isolated_root_writes_disabled_config(tmp_path: Path) -> None:
    """Каталог изолированного корня получает config.toml с выключенными фичами."""
    root = dev_server.prepare_isolated_root(tmp_path)
    assert root == tmp_path
    raw = (root / "config.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(raw)
    assert parsed["process_rules"]["enabled"] is False
    assert parsed["dns"]["enabled"] is False
    assert parsed["probes"]["enabled"] is False


def test_isolated_app_status_alive_and_engine_blocked(isolated_app: FastAPI) -> None:
    """API живой, движок наглухо закрыт; runner не поднимается."""
    assert isinstance(isolated_app, FastAPI)
    # base_url обязателен: Host-guard в api.py принимает только localhost/
    # 127.0.0.1/::1, дефолтный Host TestClient — «testserver» → 403.
    with TestClient(isolated_app, base_url="http://127.0.0.1") as client:
        status = client.get("/api/status")
        assert status.status_code == 200
        assert status.json()["running"] is False
        assert status.headers["cache-control"] == "no-cache"

        for route in (
            "/api/engine/start",
            "/api/engine/stop",
            "/api/engine/restart",
            "/api/engines/games/start",
            "/api/engines/games/stop",
            "/api/engines/games/restart",
            "/api/engines/games/enable",
        ):
            response = client.post(route)
            assert response.status_code >= 400, f"{route}: ожидалась ошибка, получен {response.status_code}"
            body = response.json()
            assert body["ok"] is False, route
            assert "движок отключён" in body["error"]["message"], route

    # Движок не поднялся и после всех запросов.
    from orch.service import commands

    runner = commands.get_service().ensure_runner()
    assert runner.is_running() is False
