"""Dev-запуск API+UI без окна приложения (отладка UI в браузере).

Два режима:

- по умолчанию — как раньше: layout с zapret_root="C:/Zapret/Dev",
  ``create_app()`` на 127.0.0.1:8791. Кнопка «Запуск» в UI реально стартует
  движок winws2, сервис пишет в боевой ``data/`` — только для ручной отладки;
- ``--isolated`` — песочница для агентов: свежий временный ``ORCH_PROJECT_ROOT``
  (свой ``config.toml`` с выключенными фоновыми подсистемами, свой ``data/``),
  ручки жизненного цикла движка подменяются на генераторы ``RuntimeError``.
  API оборачивает любое исключение в 500 ``{ok: false, error: {message}}``
  (``orch.service.api._invoke``), поэтому кнопка «Запуск» покажет ошибку
  в UI, а не уронит сервер. Движок не запускается вообще.

Импорты ``orch.*`` — строго внутри функций: ``ORCH_PROJECT_ROOT`` обязан
стоять ДО первого импорта (layout/config/storage вычисляют ``data/`` от
корня проекта на импорте), а ``orch.service.api`` на импорте создаёт
module-level приложение и singleton-сервис.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import uvicorn
from fastapi import FastAPI

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8791

# Как в прежнем dev_server.py: установка читается по жёсткому пути
# (совпадает с DEFAULT_ZAPRET_ROOT конфига).
ZAPRET_ROOT = "C:/Zapret/Dev"

# config.toml изолированного корня — образец из tests/conftest.py: без
# [process_rules]/[dns] enabled=false импорт orch.service.api стартовал бы
# фоновые резолверы. [probes] — дополнение против «изолированного» сервера,
# который иначе гонял бы реальные сетевые пробы каждые 30 c (дефолт
# probes.interval_sec) параллельно работающему приложению.
ISOLATED_CONFIG_TOML = (
    "[process_rules]\n"
    "enabled = false\n"
    "\n"
    "[dns]\n"
    "enabled = false\n"
    "\n"
    "[probes]\n"
    "enabled = false\n"
)

ISOLATED_ENGINE_ERROR = "isolated dev-server: движок отключён"

# Ручки сервис-слоя, управляющие процессом winws2: мастер-кнопки UI
# (engine_start/stop/restart) и per-instance операции /api/engines/{name}/*
# (engine_instance_*; set_enabled — тумблер «games», тоже стартует движок).
ENGINE_LIFECYCLE_METHODS: tuple[str, ...] = (
    "engine_start",
    "engine_restart",
    "engine_stop",
    "engine_instance_start",
    "engine_instance_stop",
    "engine_instance_restart",
    "engine_instance_set_enabled",
)


def prepare_isolated_root(root: str | Path | None = None) -> Path:
    """Каталог изолированного проекта с config.toml (фоновые фичи выключены).

    ``root=None`` — свежий ``tempfile.mkdtemp(prefix="orch-dev-")`` (боевой
    запуск скрипта); тесты передают свой tmp-каталог, чтобы не мусорить.
    Переменную окружения выставляет вызывающий (main) — до импорта orch.*.
    """
    target = Path(root) if root is not None else Path(tempfile.mkdtemp(prefix="orch-dev-"))
    target.mkdir(parents=True, exist_ok=True)
    (target / "config.toml").write_text(ISOLATED_CONFIG_TOML, encoding="utf-8")
    return target


def _disable_engine() -> None:
    """Подменяет ручки движка singleton-сервиса на генераторы RuntimeError.

    ``orch.service.api._invoke`` ловит любое исключение и отдаёт
    500 ``{ok: false, error: {message}}`` — сервер остаётся жив, UI показывает
    текст ошибки. Подмена на экземпляре, а не на классе: остальные приложения
    процесса (в т.ч. тесты с собственными OrchestraService) не затрагиваются.
    """
    from orch.service.commands import get_service

    def _forbidden(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError(ISOLATED_ENGINE_ERROR)

    service = get_service()
    for name in ENGINE_LIFECYCLE_METHODS:
        setattr(service, name, _forbidden)


def build_app(*, isolated: bool) -> FastAPI:
    """Собирает FastAPI-приложение с dev no-cache middleware.

    ``isolated=True`` дополнительно глушит ручки движка (см. ``_disable_engine``):
    агент может открывать веб-UI и ходить по API, но не запустить winws2.
    Требование к вызывающему: ``ORCH_PROJECT_ROOT`` уже выставлен (если нужна
    изоляция) — первый импорт orch.* происходит здесь.
    """
    from orch.infra import layout as layout_mod
    from orch.service.api import create_app

    layout_mod.activate(zapret_root=ZAPRET_ROOT)
    app = create_app()

    if isolated:
        _disable_engine()

    # Dev-итерация UI: браузер не должен кэшировать статику между правками
    @app.middleware("http")
    async def _no_cache(request: Any, call_next: Any) -> Any:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache"
        return response

    return app


def main(argv: list[str] | None = None) -> int:
    """Точка входа: ``python scripts/dev_server.py [--isolated] [--host H] [--port N]``."""
    parser = argparse.ArgumentParser(description="dev-сервер API+UI оркестратора")
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="песочница: временный ORCH_PROJECT_ROOT и запрет запуска движка",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="адрес слушающего сокета (по умолчанию 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="порт (по умолчанию 8791)")
    args = parser.parse_args(argv)

    if args.isolated:
        root = prepare_isolated_root()
        # ДО первого импорта orch.*: layout/config/storage вычисляют data/
        # от корня проекта в момент импорта.
        os.environ["ORCH_PROJECT_ROOT"] = str(root)
        print(f"ISOLATED ROOT: {root}")

    app = build_app(isolated=args.isolated)

    from orch.infra.layout import get_layout

    data_root = get_layout().data_root
    print(f"DEV SERVER: http://{args.host}:{args.port}/  data_root={data_root}  isolated={args.isolated}")

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", loop="asyncio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
