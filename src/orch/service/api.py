"""FastAPI приложения-оркестратора: все эндпоинты docs/api-contract.md.

Форматы ответов:

- GET-эндпоинты — точные объекты из контракта (status, списки, рейтинги, настройки);
- мутации — {ok: true, ...} (restart-мутации добавляют {restarted: true|false});
- ошибки движка — 500 {ok: false, error: {message}} (контракт:
  «Ошибки движка не прерывают запрос» — сервер продолжает работать);
- невалидные аргументы запроса (ValueError из runner'а) — 400 в той же форме;
- запрос с Host вне whitelist — 403 в той же форме (защита от DNS-rebinding).

SSE /api/events реализован без сторонних зависимостей: StreamingResponse +
asyncio-мост (asyncio.to_thread) из потокобезопасной очереди шины (threading).
Хендлеры объявлены обычными ``def`` — FastAPI исполняет их в threadpool,
поэтому блокирующие start/stop не замирают event loop (SSE продолжает жить).
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import sys
import threading
from dataclasses import asdict
from typing import Any, Callable, Literal

from fastapi import Body, FastAPI, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Scope
from starlette.responses import Response
from pydantic import BaseModel, ConfigDict

from orch.core.strategy_describe import describe_strategy_info
from orch.service.commands import OrchestraService, ServiceError, get_service
from orch.service.updates import UpdateChecker, build_version

# Heartbeat из контракта: раз в 15 с без событий отдаём `event: ping`.
_SSE_IDLE_TIMEOUT_SEC = 15.0

# Имена хостов, на которые согласен отвечать API. Приложение слушает 127.0.0.1,
# поэтому чужие имена (evil.com, резолвящийся в 127.0.0.1) — признак DNS-rebinding:
# отвечаем 403. Порты любые, IPv6 принимается и в скобочной форме («[::1]:8790»).
# Whitelist — константой здесь, а не в config.py: это не пользовательская настройка.
_ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class RevalidatingStaticFiles(StaticFiles):
    """Reuse unchanged bytes, but never serve stale UI after a local update."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


class LearnedResetRequest(BaseModel):
    # A typo in the mode must not accidentally trigger a destructive reset.
    model_config = ConfigDict(extra="forbid")
    order: Literal["keep", "recalculate"] = "keep"


def _sse_chunk(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


def _error_response(message: Any, status_code: int = 500) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content={"ok": False, "error": {"message": str(message)}}
    )


def _host_name(host_header: str | None) -> str:
    """Имя хоста из заголовка Host без порта: «[::1]:8790» → «::1», «LOCALHOST:80» → «localhost»."""
    host = (host_header or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):  # IPv6 в скобочной форме: "[::1]" либо "[::1]:8790"
        end = host.find("]")
        return host[: end + 1] if end == -1 else host[1:end]
    if host.count(":") == 1:  # "127.0.0.1:8790" — имя/адрес плюс порт
        return host.split(":", 1)[0]
    return host  # голый IPv6 ("::1") — порта без скобок быть не может


class _HostGuardMiddleware:
    """ASGI-фильтр по Host-заголовку; стоит на уровне app, поэтому накрывает и /api/*, и статику.

    Чистый ASGI, а не BaseHTTPMiddleware: SSE-поток /api/events не проходит через
    лишний слой с собственной task-группой (там исторически ломается disconnect).
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            host: str | None = None
            for name, value in scope.get("headers") or ():
                if name == b"host":
                    host = value.decode("latin-1")
                    break
            if _host_name(host) not in _ALLOWED_HOSTS:
                response = _error_response(
                    f"Host не разрешён: {host or '<отсутствует>'}", status_code=403
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _static_dir() -> str | None:
    """Каталог статики UI: в frozen-сборке — внутри sys._MEIPASS,
    в dev — рядом с исходником (src/orch/ui/static). None если каталога нет."""
    if getattr(sys, "frozen", False):
        base = os.path.join(sys._MEIPASS, "orch", "ui", "static")  # type: ignore[attr-defined]
    else:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ui", "static")
    base = os.path.normpath(base)
    return base if os.path.isdir(base) else None


def create_app(
    service: OrchestraService | None = None,
    on_exit: Any = None,
    on_heartbeat: Any = None,
    on_show_seq: Callable[[], int] | None = None,
    on_show_request: Callable[[], int] | None = None,
    *,
    update_checker: UpdateChecker | None = None,
    delta_updater: Any = None,
) -> FastAPI:
    """Собирает приложение. ``service`` можно передать (тесты), иначе singleton.

    ``on_exit`` — колбэк закрытия приложения (вызывается из /api/app/exit);
    в app.py это гашение окна браузера и штатный выход, в тестах/dev — None.
    ``on_heartbeat`` — колбэк живости страницы UI (/api/app/heartbeat).
    ``on_show_seq`` — колбэк счётчика «показать окно» (/api/app/show-seq):
    Electron-оболочка опрашивает его, рост seq = поднять окно (второй
    запуск exe); без колбэка эндпоинт отвечает постоянным 0.
    ``on_show_request`` — колбэк запроса «показать окно» (POST /api/app/show):
    инкремент show-seq (+ Qt-сигнал в qt-режиме); зовёт второй экземпляр
    оболочки, которому UIPI не даёт дёрнуть 'second-instance' у повышенного
    первого. Без колбэка — 0, как у show-seq.
    ``update_checker`` — проверка релизов, которой управляет фоновый процесс.
    """
    svc = service if service is not None else get_service()
    updates = update_checker if update_checker is not None else UpdateChecker("", build_version())
    app = FastAPI(title="ZapretAuto", version="1")
    app.add_middleware(_HostGuardMiddleware)

    def _invoke(
        handler: Any,
        *args: Any,
        bad_request_on_value_error: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Выполняет операцию сервис-лка, превращая любые ошибки в 500-контракт.

        ``bad_request_on_value_error``: ValueError из валидации аргументов (например,
        мусорный log_id, который отвергает runner) — это ошибка клиента, а не сбой
        сервера, поэтому 400 в том же формате.
        """
        try:
            return handler(*args, **kwargs)
        except ValueError as exc:
            if bad_request_on_value_error:
                return _error_response(exc, status_code=400)
            return _error_response(f"{type(exc).__name__}: {exc}")
        except ServiceError as exc:
            return _error_response(exc)
        except Exception as exc:  # непредвиденное не должно ронять сервер
            return _error_response(f"{type(exc).__name__}: {exc}")

    # ==================== Engine / status ====================

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        return _invoke(svc.status)

    @app.get("/api/pass-first")
    def api_pass_first_status() -> dict[str, Any]:
        return _invoke(svc.pass_first_status)

    @app.put("/api/pass-first")
    def api_pass_first_save(payload: Any = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.pass_first_save, payload, bad_request_on_value_error=True)

    @app.post("/api/app/exit")
    def api_app_exit(request: Request) -> Any:
        """Закрыть приложение целиком (пункт меню трея; эндпоинт — для совместимости).

        Колбэк из app.py гасит окно браузера и останавливает движок штатно.
        Без колбэка (dev-запуск API без приложения) — 400. Выход запускается
        после отправки ответа (Timer), чтобы клиент успел получить {ok: true}.
        Reason (кто и чем вышел) попадает в лог инструментации выхода app.py.
        """
        if on_exit is None:
            return _error_response(
                "выход недоступен: приложение запущено без колбэка выхода",
                status_code=400,
            )
        try:
            client_host = request.client.host if request.client else "<нет>"
        except Exception:
            client_host = "<ошибка чтения>"
        try:
            user_agent = (request.headers.get("user-agent") or "<нет>")[:80]
        except Exception:
            user_agent = "<ошибка чтения>"
        reason = f"api:/api/app/exit client={client_host} ua={user_agent}"
        threading.Timer(0.2, on_exit, args=(reason,)).start()
        return {"ok": True}

    @app.post("/api/app/heartbeat")
    def api_app_heartbeat() -> dict[str, Any]:
        """Телеметрия страницы UI (шлёт heartbeat каждые 15 c).

        С появлением трея heartbeat НИЧЕГО не гасит: приложение живёт в
        трее при закрытом окне, выход — из трея или /api/app/exit.
        Эндпоинт оставлен как живой признак UI (совместимость).
        """
        if on_heartbeat is not None:
            on_heartbeat()
        return {"ok": True}

    @app.get("/api/app/show-seq")
    def api_app_show_seq() -> dict[str, Any]:
        """Счётчик запросов «показать окно» (второй запуск exe).

        Electron-оболочка опрашивает эндпоинт: рост seq = показать/поднять
        окно (Qt-режиму это не нужно — там тот же сигнал доставляется
        Qt-хабом напрямую). Без колбэка (dev-запуск API без приложения) —
        постоянный 0, чтобы опрашивающая оболочка не получала 404.
        """
        if on_show_seq is None:
            return {"seq": 0}
        return _invoke(lambda: {"seq": int(on_show_seq())})

    @app.post("/api/app/show")
    def api_app_show() -> dict[str, Any]:
        """Запрос показать окно: инкремент show-seq + Qt-сигнал в qt-режиме.

        Зовёт второй экземпляр оболочки, которому UIPI не даёт дёрнуть
        'second-instance' у повышенного первого; оболочка опознаёт запрос
        опросом GET /api/app/show-seq. Без колбэка (dev-запуск API без
        приложения) — постоянный 0, чтобы второй экземпляр не получал 404.
        """
        if on_show_request is None:
            return {"seq": 0}
        return _invoke(lambda: {"seq": int(on_show_request())})

    @app.get("/api/app/update")
    def api_app_update() -> dict[str, Any]:
        """Возвращает текущее состояние проверки релизов."""
        return updates.status()

    @app.post("/api/app/update/check")
    def api_app_update_check() -> dict[str, Any]:
        """Запрашивает фоновую проверку и сразу возвращает её состояние."""
        return updates.request_check()

    @app.get("/api/app/update/delta")
    def api_delta_status() -> dict[str, Any]:
        if delta_updater is None:
            return {"state": "idle"}
        return delta_updater.status()

    @app.post("/api/app/update/delta/start")
    def api_delta_start() -> Any:
        if delta_updater is None:
            return _error_response("Обновление недоступно", status_code=400)
        return _invoke(delta_updater.start, bad_request_on_value_error=True)

    @app.post("/api/app/update/delta/apply")
    def api_delta_apply() -> Any:
        if delta_updater is None or on_exit is None:
            return _error_response("Установка обновления недоступна", status_code=400)
        result = _invoke(delta_updater.apply, bad_request_on_value_error=True)
        if isinstance(result, dict) and result.get("state") == "applying":
            threading.Timer(0.2, on_exit, args=("update",)).start()
        return result

    @app.post("/api/engine/start")
    def api_engine_start() -> dict[str, Any]:
        return _invoke(svc.engine_start)

    @app.post("/api/engine/stop")
    def api_engine_stop() -> dict[str, Any]:
        return _invoke(svc.engine_stop)

    @app.post("/api/engine/restart")
    def api_engine_restart() -> dict[str, Any]:
        return _invoke(svc.engine_restart)

    # ==================== Экземпляры движка ([engines], docs/engine-instances.md) ====================
    # Мастер — прежние /api/engine/start|stop|restart: при [engines].enabled = true
    # это zapret целиком — «general» поднимается всегда, «games» по тумблеру.
    # Здесь — per-instance статус и операции над одним экземпляром («games»).
    # Неизвестное имя/выключенная фича/primary («general» — он и есть мастер,
    # собственного тумблера у него нет) — 400 (ошибка клиента, не сбой сервера).

    @app.get("/api/engines")
    def api_engines() -> dict[str, Any]:
        """Статус экземпляров: ``{enabled, primary, instances: {name: {...}}}``."""
        return _invoke(svc.engines_status)

    @app.post("/api/engines/{name}/start")
    def api_engine_instance_start(name: str) -> dict[str, Any]:
        return _invoke(svc.engine_instance_start, name, bad_request_on_value_error=True)

    @app.post("/api/engines/{name}/stop")
    def api_engine_instance_stop(name: str) -> dict[str, Any]:
        return _invoke(svc.engine_instance_stop, name, bad_request_on_value_error=True)

    @app.post("/api/engines/{name}/restart")
    def api_engine_instance_restart(name: str) -> dict[str, Any]:
        return _invoke(svc.engine_instance_restart, name, bad_request_on_value_error=True)

    @app.post("/api/engines/{name}/enable")
    def api_engine_instance_enable(
        name: str, payload: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        """Тумблер одного экземпляра: ``{enabled: true|false, persist: true|false}``.

        Единственный тумблер — «games»: выключение гасит игровой экземпляр
        (общий продолжает работать), включение стартует его поверх
        неизменного «general». Для «general» — 400: он управляется кнопкой
        «Запуск/Остановка» (мастером), собственных тумблера и per-instance
        ручек у него нет (docs/engine-instances.md «Постоянное деление»).

        ``enabled`` по умолчанию — «вкл». ``persist`` по умолчанию — true:
        тумблер пишется в config.toml (значение ``enabled`` у этого
        ``[[engines.instances]]``), поэтому действует и после перезапуска
        сервиса; ``persist: false`` — прежнее runtime-only поведение.
        Ответ ``{ok, engine: {...}, persisted: bool}``: ``engine.enabled`` —
        итоговое значение, то же, что в ``GET /api/engines``.
        """

        body = payload or {}
        return _invoke(
            svc.engine_instance_set_enabled,
            name,
            bool(body.get("enabled", True)),
            persist=bool(body.get("persist", True)),
            bad_request_on_value_error=True,
        )

    @app.post("/api/learned/reset")
    def api_learned_reset(payload: LearnedResetRequest = Body(default=LearnedResetRequest())) -> dict[str, Any]:
        return _invoke(svc.learned_reset, order=payload.order)

    @app.post("/api/import/zapretgui")
    def api_import_zapretgui() -> dict[str, Any]:
        return _invoke(svc.import_zapretgui)

    # ==================== SSE live events ====================

    @app.get("/api/events")
    async def api_events(request: Request) -> StreamingResponse:
        subscriber = svc.bus.subscribe()

        async def stream():
            try:
                # Мгновенный стартовый статус, чтобы клиент не ждал изменений.
                yield _sse_chunk("status", _invoke(svc.status))
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        # Мост из потоковой шины: ждем событие в executor-треде,
                        # пока не появится событие либо не истечёт heartbeat-таймаут.
                        item = await asyncio.to_thread(
                            subscriber.get, True, _SSE_IDLE_TIMEOUT_SEC
                        )
                    except queue.Empty:
                        yield "event: ping\ndata: {}\n\n"
                        continue
                    except RuntimeError:
                        # Executor уже выключен — остановка цикла событий
                        # (шатдаун приложения); тихо завершаем поток.
                        break
                    yield _sse_chunk(item.event, item.data)
            finally:
                svc.bus.unsubscribe(subscriber)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ==================== Логи (история) ====================

    @app.get("/api/logs")
    def api_logs() -> list[dict[str, Any]]:
        return _invoke(svc.logs_list)

    @app.get("/api/logs/{log_id}")
    def api_log_read(
        log_id: str,
        max_bytes: int = Query(default=1_048_576),
    ) -> dict[str, Any]:
        return _invoke(
            svc.log_read, log_id, max_bytes, bad_request_on_value_error=True
        )

    @app.delete("/api/logs/{log_id}")
    def api_log_delete(log_id: str) -> dict[str, Any]:
        return _invoke(svc.log_delete, log_id, bad_request_on_value_error=True)

    @app.post("/api/logs/clear")
    def api_logs_clear() -> dict[str, Any]:
        return _invoke(svc.logs_clear)

    # ==================== Списки обучения: locked ====================

    @app.get("/api/locked")
    def api_locked_list(
        filter_text: str = Query(default="", alias="filter"),
        askey: str = Query(default=""),
    ) -> dict[str, Any]:
        return _invoke(svc.locked_list, filter_text=filter_text, askey=askey)

    @app.post("/api/locked")
    def api_user_lock(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.user_lock, payload)

    @app.delete("/api/locked")
    def api_user_unlock(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.user_unlock, payload)

    # ==================== Списки обучения: blocked ====================

    @app.get("/api/blocked")
    def api_blocked_list(
        filter_text: str = Query(default="", alias="filter"),
    ) -> dict[str, Any]:
        return _invoke(svc.blocked_list, filter_text=filter_text)

    @app.post("/api/blocked")
    def api_block_strategy(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.block_strategy, payload)

    @app.delete("/api/blocked")
    def api_unblock_strategy(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.unblock_strategy, payload)

    # ==================== Whitelist ====================

    @app.get("/api/whitelist")
    def api_whitelist_list() -> dict[str, Any]:
        return _invoke(svc.whitelist_list)

    @app.post("/api/whitelist")
    def api_whitelist_add(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.whitelist_add, payload)

    @app.delete("/api/whitelist")
    def api_whitelist_remove(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.whitelist_remove, payload)

    # ==================== Игровые серверы (группа game) ====================

    @app.get("/api/game-servers")
    def api_game_servers_list() -> dict[str, Any]:
        return _invoke(svc.game_servers_list)

    @app.post("/api/game-servers")
    def api_game_servers_add(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.game_servers_add, payload, bad_request_on_value_error=True)

    @app.delete("/api/game-servers")
    def api_game_servers_remove(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.game_servers_remove, payload, bad_request_on_value_error=True)

    # ==================== Рейтинги / история ====================

    @app.get("/api/ratings")
    def api_ratings(
        limit: int = Query(default=100),
        q: str = Query(default=""),
        include: list[str] | None = Query(default=None),
    ) -> dict[str, Any]:
        return _invoke(svc.ratings, limit, q, include=include)

    @app.delete("/api/history")
    def api_history_clear(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.history_clear, payload)

    # ==================== Настройки ====================

    @app.get("/api/settings")
    def api_settings_get() -> dict[str, Any]:
        return _invoke(svc.settings_get)

    @app.put("/api/settings")
    def api_settings_update(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.settings_update, payload)

    # ==================== Пробы (probes) ====================

    @app.get("/api/probes/status")
    def api_probes_status() -> dict[str, Any]:
        return _invoke(svc.probes_status)

    @app.get("/api/probes/results")
    def api_probes_results(
        limit: int = Query(default=200),
        mode: str = Query(default=""),
    ) -> list[dict[str, Any]]:
        return _invoke(svc.probes_results, limit, mode)

    @app.post("/api/probes/run")
    def api_probes_run() -> dict[str, Any]:
        return _invoke(svc.probes_run)

    @app.post("/api/probes/check")
    def api_probes_check(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        """Ручная проверка по клику: одна синхронная проба {target, mode=baseline|verified}."""
        return _invoke(svc.probes_check, (payload or {}).get("target"), (payload or {}).get("mode", "baseline"))

    @app.get("/api/probes/config")
    def api_probes_config_get() -> dict[str, Any]:
        return _invoke(svc.probes_config_get)

    @app.put("/api/probes/config")
    def api_probes_config_update(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.probes_config_update, payload)

    # ==================== Приоры (priors) ====================

    @app.get("/api/priors")
    def api_priors_get() -> dict[str, Any]:
        return _invoke(svc.priors_get)

    @app.post("/api/priors/reset")
    def api_priors_reset() -> dict[str, Any]:
        return _invoke(svc.priors_reset)

    @app.post("/api/priors/detect_network")
    def api_priors_detect_network() -> dict[str, Any]:
        return _invoke(svc.priors_detect_network)

    # ==================== DNS-политика (docs/dns-policy.md) ====================

    @app.get("/api/dns/status")
    def api_dns_status() -> dict[str, Any]:
        """Статус DNS-детектора: режим, последние [DNS-MISMATCH], пиннинг.

        Живёт в core (``orch.core.dns_policy`` singleton), а не в сервис-лка:
        политика стартует из create_app и подписывается на шину сама, метода
        сервис-слоя не требует. ``status()`` never-throw — при любой ошибке
        отдаёт безопасный минимум через тот же контракт ошибок.
        """
        from orch.core import dns_policy

        return _invoke(dns_policy.status)

    # ==================== Парковка (parked) ====================

    @app.get("/api/parked")
    def api_parked_list() -> dict[str, Any]:
        return _invoke(svc.parked_list)

    @app.post("/api/parked/unpark")
    def api_parked_unpark(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.parked_unpark, payload)

    # ==================== Process rules (исключение процессов из движка) ====================

    @app.get("/api/process-rules")
    def api_process_rules_list() -> dict[str, Any]:
        return _invoke(svc.process_rules_list)

    @app.put("/api/process-rules")
    def api_process_rules_save(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.process_rules_save, payload)

    @app.post("/api/process-rules/add")
    def api_process_rules_add(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.process_rules_add, payload)

    @app.post("/api/process-rules/remove")
    def api_process_rules_remove(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.process_rules_remove, payload)

    @app.post("/api/process-rules/toggle")
    def api_process_rules_toggle(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        return _invoke(svc.process_rules_toggle, payload)

    @app.get("/api/process-rules/status")
    def api_process_rules_status() -> dict[str, Any]:
        return _invoke(svc.process_rules_status)

    @app.post("/api/process-rules/run")
    def api_process_rules_run() -> dict[str, Any]:
        return _invoke(svc.process_rules_run)

    # ==================== Политика по процессам (docs/process-attribution.md §5) ====================

    @app.get("/api/processes/observed")
    def api_processes_observed(limit: int = Query(default=500)) -> dict[str, Any]:
        """Наблюдаемые процессы: ``{processes: [{name, pid, connections, last_seen, policy}]}``.

        Процессы без явной политики отдаются с ``policy: "auto"`` (контракт §5):
        страница «Процессы» строит по этому списку селекторы политики.
        """
        return _invoke(svc.processes_observed, limit)

    @app.get("/api/process-policies")
    def api_process_policies_get() -> dict[str, Any]:
        return _invoke(svc.process_policies_get)

    @app.put("/api/process-policies")
    def api_process_policies_save(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        """PUT ``{enabled?, policies}`` → ``{ok}``; регенерация lua-init + рестарт движка.

        Ошибка валидации (имя процесса/значение/номер стратегии) — 400 с текстом,
        файл конфига при этом не меняется.
        """
        return _invoke(svc.process_policies_save, payload, bad_request_on_value_error=True)

    # ==================== Каталог стратегий ====================

    @app.get("/api/strategies/catalog")
    def api_strategy_catalog_get() -> dict[str, Any]:
        return _invoke(svc.strategy_catalog_list)

    @app.post("/api/strategies/catalog/import")
    def api_strategy_catalog_import() -> dict[str, Any]:
        return _invoke(lambda: {"ok": True, "counts": svc.import_strategy_catalog()})

    @app.get("/api/strategies/describe")
    def api_strategy_describe(
        askey: str = Query(default=""),
        no: str = Query(default=""),
    ) -> Any:
        """Расшифровка номера стратегии (``describe_strategy_info`` для веб-UI).

        Qt зовёт ``orch.core.strategy_describe.describe_strategy_info``
        in-process; веб-оболочка не может — потому эта ручка. Читается
        РАБОЧАЯ копия конфига (``user/lua/circular-config.runtime.txt``),
        как её видит живой движок.

        Параметры принимаются строками, а не ``int``: невалидные значения
        (пустой ``askey``, нечисловой ``no``) обязаны давать 400 по общему
        контракту ошибок, а не FastAPI-422. Блок/номер не найдены — 404.
        """
        def _describe() -> Any:
            key = askey.strip()
            if not key:
                raise ValueError("пустой askey")
            try:
                number = int(no.strip())
            except ValueError:
                raise ValueError(f"нечисловой номер стратегии: {no!r}") from None
            info = describe_strategy_info(key, number)
            if info is None:
                return _error_response("стратегия не найдена", status_code=404)
            return {"ok": True, "info": asdict(info)}

        return _invoke(_describe, bad_request_on_value_error=True)

    @app.post("/api/strategies/catalog/toggle")
    def api_strategy_catalog_toggle(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        """Переключение enabled-флага записи каталога по (catalog, key)."""
        body = payload or {}
        return _invoke(
            lambda: {
                "ok": True,
                **svc.toggle_strategy_catalog_entry(
                    body.get("catalog"), body.get("key"), bool(body.get("enabled"))
                ),
            }
        )

    # Старт фоновых подсистем сервиса (prober/parker) вместе со сборкой приложения.
    # Не должен ронять создание app: при выключенных фичах start() — no-op.
    try:
        svc.start()
    except Exception:
        pass

    # DNS-политика (docs/dns-policy.md): детектор спуфа системного DNS +
    # пиннинг DoH→ipset. Singleton стартует своим потоком при [dns] enabled
    # (иначе no-op); хосты-кандидаты приходят из подписки на шину (строки лога
    # движка, SSE ``log``). Интеграция живёт здесь, а не в сервис-лке.
    try:
        from orch.core import dns_policy

        dns_policy.start_default(bus=svc.bus)
    except Exception:
        pass

    # UI-статика маунтится ПОСЛЕДНЕЙ: все /api/* маршруты выше имеют приоритет,
    # mount "/" ловит только "/", "/app.js", "/styles.css", "/js/*" и т.п.
    static = _static_dir()
    if static:
        app.mount("/", RevalidatingStaticFiles(directory=static, html=True), name="ui")

    return app


# Точка входа uvicorn: orch.service.api:app (порт/хост — из config.toml, задаёт app.py).
app = create_app()
