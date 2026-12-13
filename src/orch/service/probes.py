"""App-side пробы (задача 2 из docs/probes-and-priors.md): модуль ``service/probes.py``.

``Prober`` — периодический цикл проб из сервисного слоя (свой поток + asyncio loop,
как monitor-тред в service/commands.py):

- ``resolve_doh(host)`` — DoH JSON (``accept: application/dns-json``) по очереди из
  ``probes_doh_endpoints``, stdlib urllib, парсит ``Answer[].data`` A-записей;
- baseline-проба — сокет биндится на свободный порт из пула
  ``[probes_baseline_port_min..max]`` (движок эти пакеты не видит, см. raw_filter_and),
  connect ``ip:443`` + TLS wrap (``server_hostname=host``) + ``GET /generate_204``,
  вердикт — по факту любого корректного HTTP-ответа (см. ``_parse_http_status``),
  замер RTT (connect+handshake); если пул исчерпан (``_acquire_local_port`` -> None),
  проба всё равно выполняется (расписание/тайминги не меняются), но идёт с
  ephemeral-портом ЧЕРЕЗ движок и честно помечается ``port_source: "ephemeral"``;
- verified-проба — обычный сокет (ephemeral port, трафик идёт через движок), та же
  логика; цель только из locked-хостов (``storage.get_orchestra_locked_map`` по всем
  askey), стратегия из locked map попадает в поле результата;
- цели цикла: parked (приоритет) + фиксированный check-список для baseline,
  locked-хосты (до ``probes_max_targets`` суммарно) для verified;
- каждый результат -> dict ``{ts, target, mode, ok, rtt_ms, detail, strategy, port_source}`` ->
  секция ``probe_results`` (ring, cap 500) + EventBus ``probe_result``, в конце цикла
  ``probe_cycle`` ``{ts, n, ok_count}``;
- ``port_source`` — откуда взялся локальный порт пробы: ``"baseline_pool"`` (порт из пула,
  проба изолирована от движка) или ``"ephemeral"`` (пул исчерпан либо это verified-проба —
  трафик шёл через движок). Результат с ``ephemeral`` НЕ считается baseline-изолированным:
  в priors-счётчик «сеть жива» (``net:<profile>``) он не идёт, поэтому вывод «baseline
  работает / не работает» им не усиливается никогда. Поле опционально при ЧТЕНИИ
  (старые записи без него трактуются по ``mode``: verified -> ephemeral, иначе пул);
  при формировании результата проставляется всегда;
- разовая проба одного target — ``probe_one`` (async) / ``probe_one_sync`` (для API):
  baseline — сокет из пула baseline-портов, verified — ephemeral + стратегия из locked map;
  результат тот же dict + запись в секцию + bus ``probe_result`` + priors.note_result,
- интерпретация в ``orch.core.priors.note_result`` (guarded ImportError — модуль
  может быть не собран: тогда только пишем в секции/события).

Prober никогда не падает: все исключения ловятся и логируются через
``orch.infra.logger.log``.
"""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from orch.infra import config as _config
from orch.infra import storage
from orch.infra.logger import log
from orch.service.events import EventBus
from orch.service.events import bus as default_bus

# Фиксированный check-список baseline-целей (docs: дефолтный набор).
DEFAULT_BASELINE_TARGETS: tuple[str, ...] = (
    "youtube.com",
    "google.com",
    "discord.com",
    "cloudflare.com",
    "github.com",
    "wikipedia.org",
)

# Ring-буфер результатов проб в секции probe_results.
PROBE_RESULTS_CAP = 500

# port_source результата пробы (поле результата): откуда взялся локальный порт.
PORT_SOURCE_BASELINE_POOL = "baseline_pool"  # порт из пула — проба изолирована от движка
PORT_SOURCE_EPHEMERAL = "ephemeral"  # пула нет / verified — трафик шёл через движок

# Фолбэк сетевого профиля, если секция priors ещё пуста.
DEFAULT_NETWORK_PROFILE = "default"

# Сколько байт тела пробы читаем максимум (generate_204 отвечает без тела).
_MAX_RESPONSE_BYTES = 65536


def _port_source(value: Any, mode: str | None) -> str:
    """port_source результата пробы: ``baseline_pool`` | ``ephemeral``.

    Уже проставленное валидное значение уважается; иначе (старые записи без поля,
    мусор) — по ``mode``: verified всегда идёт через движок с ephemeral-портом,
    остальное — историческая запись baseline-пробы (до появления поля такие считались
    изолированными).
    """
    source = str(value or "").strip().lower()
    if source in (PORT_SOURCE_BASELINE_POOL, PORT_SOURCE_EPHEMERAL):
        return source
    return PORT_SOURCE_EPHEMERAL if str(mode or "").strip().lower() == "verified" else PORT_SOURCE_BASELINE_POOL


def _parse_http_status(body: bytes) -> tuple[int, str]:
    """Статус HTTP-ответа пробы: ``(status, status_line)``; ``status == 0`` — ответа нет.

    Ноль возвращается, когда ответа фактически нет: пустое тело, TLS/сокетный мусор,
    битая или не-HTTP status line. Именно ``status == 0`` — единственный признак провала
    пробы; любой разобранный код (100..999) означает «сервер ответил, путь жив».
    """
    if not body:
        return 0, ""
    status_line = body.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    parts = status_line.split(" ", 2)
    if len(parts) < 2:
        return 0, status_line
    if not parts[0].upper().startswith("HTTP/"):
        return 0, status_line
    code = parts[1]
    if len(code) != 3 or not code.isdigit():
        return 0, status_line
    status = int(code)
    if status < 100:
        return 0, status_line
    return status, status_line


# ─────────────────────────────────────────────────────────────────────────
# Публичный IP (задача 2: fetch_public_ip)
# ─────────────────────────────────────────────────────────────────────────

# Открыватель БЕЗ системного прокси: пробы обязаны мерить прямой путь,
# а env HTTP(S)_PROXY (sysproxy -> Karing и т.п.) уводил бы DoH/публичный-IP
# через прокси и искажал результаты (все цели падали "doh: no A record").
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fetch_public_ip_local() -> str | None:
    """Локальная копия: первый живой endpoint из probes_public_ip_endpoints."""
    try:
        cfg = _config.get_config()
        endpoints = cfg.probes_public_ip_endpoints
        timeout = cfg.probes_timeout_sec
    except Exception:
        endpoints = ()
        timeout = 5
    for endpoint in endpoints:
        try:
            request = urllib.request.Request(
                str(endpoint),
                headers={"User-Agent": "orch-probes/1.0", "Accept": "text/plain"},
            )
            with _DIRECT_OPENER.open(request, timeout=timeout) as response:
                text = response.read(64).decode("ascii", "replace").strip()
            # грубая валидация IPv4
            if text and "." in text and all(part.isdigit() and 0 <= int(part) <= 255 for part in text.split(".")):
                return text
        except Exception:
            continue
    return None


try:  # priors-coder мог уже собрать модуль — берём его реализацию
    from orch.core.priors import get_public_ip as _priors_get_public_ip  # type: ignore
except Exception:  # ImportError и любые проблемы импорта — локальный фолбэк
    _priors_get_public_ip = None  # type: ignore[assignment]


def fetch_public_ip() -> str | None:
    """Публичный IP этого хоста: из ``orch.core.priors`` если модуль доступен, иначе локально.

    Порядок: ``priors.get_public_ip()`` (если есть) -> ``priors.fetch_public_ip(endpoints,
    timeout)`` (фактическая сигнатура в core/priors.py) -> локальная копия поверх
    ``probes_public_ip_endpoints``.
    """
    if _priors_get_public_ip is not None:
        try:
            ip = _priors_get_public_ip()
            if ip:
                return str(ip)
        except Exception as exc:
            log(f"priors.get_public_ip не отработал ({exc}), фолбэк", "DEBUG")
    try:
        from orch.core import priors as _priors_mod  # type: ignore

        fetcher = getattr(_priors_mod, "fetch_public_ip", None)
        if callable(fetcher):
            cfg = _config.get_config()
            ip = fetcher(tuple(cfg.probes_public_ip_endpoints), timeout=cfg.probes_timeout_sec)
            if ip:
                return str(ip)
    except Exception as exc:
        log(f"priors.fetch_public_ip не отработал ({exc}), фолбэк на локальную реализацию", "DEBUG")
    return _fetch_public_ip_local()


# ─────────────────────────────────────────────────────────────────────────
# DoH (JSON API, stdlib urllib)
# ─────────────────────────────────────────────────────────────────────────

def resolve_doh(
    host: str,
    endpoints: tuple[str, ...] | list[str] | None = None,
    timeout: int = 5,
) -> str | None:
    """Резолвит host в IPv4 через DoH JSON API. Возвращает первый A-record или None.

    GET ``<doh>?name=<host>&type=A`` с header ``accept: application/dns-json``,
    эндпоинты перебираются по очереди до первого валидного ответа.
    """
    name = urllib.parse.quote(str(host or "").strip().rstrip("."), safe="")
    if not name:
        return None
    if endpoints is None:
        try:
            endpoints = _config.get_config().probes_doh_endpoints
        except Exception:
            endpoints = ()
    for endpoint in endpoints or ():
        url = str(endpoint).rstrip("/") + "?name=" + name + "&type=A"
        try:
            request = urllib.request.Request(
                url,
                headers={"accept": "application/dns-json", "User-Agent": "orch-probes/1.0"},
            )
            with _DIRECT_OPENER.open(request, timeout=max(1, int(timeout))) as response:
                payload = json.loads(response.read(8192).decode("utf-8", "replace"))
            if not isinstance(payload, dict):
                continue
            for answer in payload.get("Answer") or []:
                if not isinstance(answer, dict):
                    continue
                try:
                    record_type = int(answer.get("type", 0))
                except (TypeError, ValueError):
                    continue
                data = str(answer.get("data") or "").strip()
                if record_type == 1 and data:  # type A
                    return data
        except Exception:
            continue
    return None


# ─────────────────────────────────────────────────────────────────────────
# Prober
# ─────────────────────────────────────────────────────────────────────────

class Prober:
    """Периодические app-side пробы. Старт/стоп вместе с сервисом (start/stop).

    Запуск — отдельным потоком со своим asyncio loop (по месту monitor-треда
    сервиса): цикл -> sleep(interval_sec) -> цикл ...Цикл можно вызвать и вручную:
    ``run_cycle()`` (async) или ``run_cycle_sync()`` (для API, отдельный loop).
    Одну пробу одного target — ``probe_one()`` (async) / ``probe_one_sync()`` (для API).
    """

    def __init__(self, bus: EventBus | None = None) -> None:
        self._bus = bus if bus is not None else default_bus
        self._state_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event = threading.Event()
        self._running = False
        self._last_cycle: float | None = None
        self._targets_probed = 0
        # Пул локальных портов baseline-проб (движок их не видит).
        self._port_lock = threading.Lock()
        self._busy_ports: set[int] = set()
        # Точки подмены в синтетических тестах (loopback http.server без TLS).
        self._target_port = 443
        self._wrap_tls = True

    # ==================== жизненный цикл ====================

    def start(self) -> None:
        """Запускает поток проб, если probes_enabled. Идемпотентен, никогда не падает."""
        try:
            cfg = _config.get_config()
            if not cfg.probes_enabled:
                log("Prober выключен (probes.enabled=false)", "INFO")
                return
        except Exception as exc:
            log(f"Prober: не удалось прочитать конфиг ({exc}), не стартуем", "WARNING")
            return
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._running = True
            self._thread = threading.Thread(target=self._thread_main, name="orch-prober", daemon=True)
            self._thread.start()
        log("Prober запущен", "INFO")

    def stop(self) -> None:
        """Останавливает поток проб (join с таймаутом). Идемпотентен."""
        with self._state_lock:
            self._running = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=10.0)
        log("Prober остановлен", "INFO")

    def is_running(self) -> bool:
        with self._state_lock:
            return bool(self._running and self._thread is not None and self._thread.is_alive())

    def _thread_main(self) -> None:
        """Точка входа потока: свой asyncio loop + цикл проб."""
        loop = asyncio.new_event_loop()
        with self._state_lock:
            self._loop = loop
        try:
            loop.run_until_complete(self._main_loop())
        except Exception as exc:
            log(f"Prober: поток завершился с ошибкой: {exc}", "ERROR")
        finally:
            try:
                loop.close()
            except Exception:
                pass
            with self._state_lock:
                self._loop = None
                self._running = False

    async def _main_loop(self) -> None:
        while not self._stop_event.is_set():
            # Сначала спим interval — первый цикл не раньше чем через interval после старта.
            try:
                interval = max(5, int(_config.get_config().probes_interval_sec))
            except Exception:
                interval = 30
            slept = 0.0
            while slept < interval:
                if self._stop_event.is_set():
                    return
                await asyncio.sleep(0.2)
                slept += 0.2
            if self._stop_event.is_set():
                return
            try:
                await self.run_cycle()
            except Exception as exc:
                log(f"Prober: цикл проб упал (не роняем поток): {exc}", "ERROR")

    # ==================== цикл проб ====================

    def run_cycle_sync(self, timeout_sec: float = 60.0) -> dict[str, Any]:
        """Синхронный вызов одного цикла (для POST /api/probes/run из threadpool API).

        Если поток проб уже держит свой loop — ставим цикл в него через
        run_coroutine_threadsafe, иначе крутим временный loop через asyncio.run.
        """
        with self._state_lock:
            loop = self._loop
        if loop is not None and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(self.run_cycle(), loop)
            return future.result(timeout=max(1.0, timeout_sec))
        return asyncio.run(asyncio.wait_for(self.run_cycle(), timeout=max(1.0, timeout_sec)))

    async def run_cycle(self) -> dict[str, Any]:
        """Один цикл проб: выбор целей -> параллельно (семафор concurrency) -> запись.

        НЕ бросает исключений наружу (кроме совсем уж системных): каждый результат
        приводится к dict, исключения задач -> результат с detail ошибки.
        """
        cfg = _config.get_config()
        started = time.time()
        targets = self._collect_targets(cfg)
        semaphore = asyncio.Semaphore(max(1, int(cfg.probes_concurrency)))
        timeout = max(1, int(cfg.probes_timeout_sec))

        async def _one(item: tuple[str, str, int | None, str | None]) -> dict[str, Any]:
            host, mode, strategy, _askey = item
            async with semaphore:
                local_port: int | None = None
                if mode == "baseline":
                    local_port = self._acquire_local_port(cfg)
                # Пул исчерпан (local_port=None) — проба всё равно идёт, но через движок:
                # результат несёт ephemeral, чтобы не выдать себя за изолированный baseline.
                port_source = PORT_SOURCE_BASELINE_POOL if local_port is not None else PORT_SOURCE_EPHEMERAL
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(self._probe, host, mode, strategy, local_port),
                        timeout=timeout + 2,
                    )
                except asyncio.TimeoutError:
                    return self._result(host, mode, strategy, False, None, "timeout", port_source=port_source)
                except Exception as exc:
                    return self._result(
                        host, mode, strategy, False, None, f"{type(exc).__name__}: {exc}", port_source=port_source
                    )
                finally:
                    if local_port is not None:
                        self._release_local_port(local_port)

        raw = await asyncio.gather(*(_one(item) for item in targets), return_exceptions=True)
        results: list[dict[str, Any]] = []
        for index, item in enumerate(raw):
            host, mode, strategy, _askey = targets[index]
            if isinstance(item, dict):
                results.append(item)
            else:
                # путь почти недостижим (_one ловит всё) — порт неизвестен, _result решит по mode
                results.append(
                    self._result(host, mode, strategy, False, None, f"{type(item).__name__}: {item}")
                )

        # Ring в секцию probe_results (cap 500).
        try:
            existing = storage.get_json_section(storage.SECTION_PROBE_RESULTS, [])
            if not isinstance(existing, list):
                existing = []
            existing.extend(results)
            storage.set_json_section(storage.SECTION_PROBE_RESULTS, existing[-PROBE_RESULTS_CAP:])
        except Exception as exc:
            log(f"Prober: не удалось записать probe_results: {exc}", "ERROR")

        ok_count = 0
        for index, result in enumerate(results):
            if result.get("ok"):
                ok_count += 1
            try:
                self._bus.publish("probe_result", dict(result))
            except Exception:
                pass
            askey = targets[index][3] if index < len(targets) else None
            self._interpret(result, askey)

        summary = {"ts": started, "n": len(results), "ok_count": ok_count}
        with self._state_lock:
            self._last_cycle = started
            self._targets_probed = len(results)
        try:
            self._bus.publish("probe_cycle", dict(summary))
        except Exception:
            pass
        return summary

    # ==================== разовая проба одного target ====================

    async def probe_one(self, target: str, mode: str = "baseline", port: int = 443) -> dict[str, Any]:
        """Одна проба одного target (ручной запуск из API/UI). НИКОГда не бросает.

        - ``mode="baseline"`` — сокет биндится на свободный порт из пула baseline-портов
          (локальный порт берётся из пула, а ``port`` — порт назначения);
        - ``mode="verified"`` — обычный сокет (ephemeral port, трафик идёт через движок),
          стратегия берётся из locked map (по всем askey).
        ``port`` — порт назначения (connect ``ip:port``), по умолчанию 443.

        Возвращает тот же dict ``{ts, target, mode, ok, rtt_ms, detail, strategy, port_source}``,
        что и цикл (``port_source`` — см. ``_port_source``: при исчерпании пула поле несёт
        ``"ephemeral"``, хотя запрошенный ``mode`` остаётся ``"baseline"``), и выполняет ту же
        запись результата: секция ``probe_results`` (ring, cap 500)
        + bus-событие ``probe_result`` + интерпретация в ``priors.note_result`` (как в
        run_cycle). Любая ошибка -> ``ok=False, detail=str(exc)``.
        """
        host = str(target or "").strip().lower().rstrip(".")
        mode = "verified" if str(mode).strip().lower() == "verified" else "baseline"
        strategy: int | None = None
        askey: str | None = None
        try:
            if not host:
                raise ValueError("пустой target")
            remote_port = int(port)
            cfg = _config.get_config()
            timeout = max(1, int(cfg.probes_timeout_sec))
            local_port: int | None = None
            if mode == "verified":
                strategy, askey = self._strategy_from_locked(host)
            else:
                # baseline: локальный порт из пула (движок эти пакеты не видит)
                local_port = self._acquire_local_port(cfg)
            # пул исчерпан (local_port=None) — проба идёт через движок, результат это честно скажет
            port_source = PORT_SOURCE_BASELINE_POOL if local_port is not None else PORT_SOURCE_EPHEMERAL
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(self._probe, host, mode, strategy, local_port, remote_port),
                    timeout=timeout + 2,
                )
            except asyncio.TimeoutError:
                result = self._result(host, mode, strategy, False, None, "timeout", port_source=port_source)
            except Exception as exc:
                result = self._result(
                    host, mode, strategy, False, None, f"{type(exc).__name__}: {exc}", port_source=port_source
                )
            finally:
                if local_port is not None:
                    self._release_local_port(local_port)
        except Exception as exc:
            # крайний случай (битый port/конфиг/пул): всё равно возвращаем результат-ошибку
            result = self._result(host or str(target), mode, strategy, False, None, str(exc))
        self._record_result(result, askey)
        return result

    def probe_one_sync(
        self,
        target: str,
        mode: str = "baseline",
        port: int = 443,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Синхронный запуск одной пробы (для API): через run_coroutine_threadsafe в живой
        loop потока проб, иначе временный loop через asyncio.run — по паттерну run_cycle_sync.

        ``timeout_sec=None`` — без внешнего таймаута (сама проба ограничена внутренним
        ``probes_timeout_sec`` + запас). НИКОГда не бросает: таймаут/любая ошибка ->
        результат с ``ok=False``.
        """
        try:
            timeout: float | None = None if timeout_sec is None else max(1.0, float(timeout_sec))
            with self._state_lock:
                loop = self._loop
            if loop is not None and loop.is_running():
                future = asyncio.run_coroutine_threadsafe(self.probe_one(target, mode, port), loop)
                return future.result(timeout=timeout)
            coro = self.probe_one(target, mode, port)
            if timeout is not None:
                coro = asyncio.wait_for(coro, timeout=timeout)
            return asyncio.run(coro)
        except Exception as exc:
            return self._result(
                str(target),
                "verified" if str(mode).strip().lower() == "verified" else "baseline",
                None,
                False,
                None,
                str(exc),
            )

    def _strategy_from_locked(self, host: str) -> tuple[int | None, str | None]:
        """Стратегия target из locked map (перебор всех askey): ``(strategy|None, askey|None)``."""
        try:
            for askey in storage.ORCHESTRA_ASKEYS:
                locked = storage.get_orchestra_locked_map(askey) or {}
                for key, strategy in locked.items():
                    if str(key).strip().lower().rstrip(".") == host:
                        try:
                            return int(strategy), askey
                        except (TypeError, ValueError):
                            return None, askey
        except Exception as exc:
            log(f"Prober: не удалось прочитать locked map для {host}: {exc}", "ERROR")
        return None, None

    def _record_result(self, result: dict[str, Any], askey: str | None = None) -> None:
        """Запись одного результата пробы: ring в секцию ``probe_results`` (cap 500) +
        bus-событие ``probe_result`` + интерпретация в priors (как в run_cycle). Не бросает.
        """
        try:
            existing = storage.get_json_section(storage.SECTION_PROBE_RESULTS, [])
            if not isinstance(existing, list):
                existing = []
            existing.append(dict(result))
            storage.set_json_section(storage.SECTION_PROBE_RESULTS, existing[-PROBE_RESULTS_CAP:])
        except Exception as exc:
            log(f"Prober: не удалось записать probe_results: {exc}", "ERROR")
        try:
            self._bus.publish("probe_result", dict(result))
        except Exception:
            pass
        self._interpret(result, askey)

    # ==================== цели цикла ====================

    def _collect_targets(self, cfg: Any) -> list[tuple[str, str, int | None, str | None]]:
        """Цели на цикл: parked (приоритет) + check-список (baseline), locked-хосты (verified).

        Возвращает список ``(host, mode, strategy, askey)``, суммарно не больше max_targets.
        """
        max_targets = max(1, int(cfg.probes_max_targets))
        targets: list[tuple[str, str, int | None, str | None]] = []

        def _have(host: str, mode: str) -> bool:
            return any(item[0] == host and item[1] == mode for item in targets)

        # Parked-цели первыми (baseline-режимом проверяем, жив ли ещё хост).
        try:
            parked = storage.get_json_section(storage.SECTION_PARKED, {}) or {}
            now = time.time()
            if isinstance(parked, dict):
                for target, entry in parked.items():
                    if len(targets) >= max_targets:
                        break
                    if not isinstance(entry, dict):
                        continue
                    if float(entry.get("until") or 0) <= now:
                        continue  # истёкшая парковка — не цель
                    host = str(target).strip().lower()
                    if host and not _have(host, "baseline"):
                        targets.append((host, "baseline", None, str(entry.get("askey") or "tls")))
        except Exception as exc:
            log(f"Prober: не удалось прочитать parked-цели: {exc}", "ERROR")

        # Фиксированный check-список.
        for host in DEFAULT_BASELINE_TARGETS:
            if len(targets) >= max_targets:
                break
            if not _have(host, "baseline"):
                targets.append((host, "baseline", None, None))

        # Locked-хосты (verified) по всем askey.
        try:
            for askey in storage.ORCHESTRA_ASKEYS:
                if len(targets) >= max_targets:
                    break
                locked = storage.get_orchestra_locked_map(askey) or {}
                for host, strategy in locked.items():
                    if len(targets) >= max_targets:
                        break
                    host = str(host).strip().lower()
                    if not host or _have(host, "verified"):
                        continue
                    try:
                        strategy_num: int | None = int(strategy)
                    except (TypeError, ValueError):
                        strategy_num = None
                    targets.append((host, "verified", strategy_num, askey))
        except Exception as exc:
            log(f"Prober: не удалось прочитать locked-цели: {exc}", "ERROR")

        return targets[:max_targets]

    # ==================== одна проба ====================

    def resolve_doh(self, host: str) -> str | None:
        """DoH-резолв цели с параметрами конфига (см. модульный resolve_doh)."""
        try:
            cfg = _config.get_config()
            return resolve_doh(host, endpoints=cfg.probes_doh_endpoints, timeout=cfg.probes_timeout_sec)
        except Exception:
            return resolve_doh(host)

    @staticmethod
    def _result(
        host: str,
        mode: str,
        strategy: int | None,
        ok: bool,
        rtt_ms: int | None,
        detail: str,
        port_source: str | None = None,
    ) -> dict[str, Any]:
        """Результат пробы. ``port_source`` (см. ``_port_source``) проставляется всегда:
        вызов без знания о пуле -> по ``mode`` (verified -> ephemeral, иначе пул).
        """
        return {
            "ts": time.time(),
            "target": str(host),
            "mode": mode,
            "ok": bool(ok),
            "rtt_ms": rtt_ms,
            "detail": str(detail)[:300],
            "strategy": strategy,
            "port_source": _port_source(port_source, mode),
        }

    def _probe(
        self,
        host: str,
        mode: str,
        strategy: int | None,
        local_port: int | None = None,
        remote_port: int | None = None,
    ) -> dict[str, Any]:
        """Блокирующая проба одного хоста (выполняется в to_thread).

        baseline: сокет биндится на local_port из пула; verified: ephemeral port.
        ``remote_port`` — порт назначения (по умолчанию ``self._target_port``, 443).
        Протокол: connect ip:remote_port -> TLS handshake (SNI=host) -> GET /generate_204.
        ``ok=True`` — если сервер ответил ЛЮБЫМ HTTP-статусом (2xx/3xx/4xx/5xx): путь до
        сервера жив, даже если это 5xx от перегруженного сервера. ``ok=False`` — только
        когда ответа нет (timeout, reset/OSError, TLS-ошибка, пустой ответ/битая status line).

        ``port_source`` считается здесь же по фактическому пути: пул дал порт — проба
        изолирована от движка, иначе (в т.ч. baseline при исчерпании пула) трафик ушёл
        через движок, и результат получает ``ephemeral``.
        """
        port_source = PORT_SOURCE_BASELINE_POOL if local_port is not None else PORT_SOURCE_EPHEMERAL
        try:
            cfg = _config.get_config()
            timeout = max(1, int(cfg.probes_timeout_sec))
        except Exception:
            timeout = 5
        try:
            ip = self.resolve_doh(host)
            if not ip:
                return self._result(host, mode, strategy, False, None, "doh: no A record", port_source=port_source)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if local_port is not None:
                    sock.bind(("", local_port))
                sock.settimeout(timeout)
                connect_port = int(remote_port) if remote_port else int(self._target_port)
                start = time.perf_counter()
                sock.connect((ip, connect_port))
                if self._wrap_tls:
                    context = ssl.create_default_context()
                    sock = context.wrap_socket(sock, server_hostname=host)
                rtt_ms = int((time.perf_counter() - start) * 1000)
                request = f"GET /generate_204 HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
                sock.sendall(request.encode("ascii"))
                chunks: list[bytes] = []
                received = 0
                while received < _MAX_RESPONSE_BYTES:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    received += len(chunk)
                body = b"".join(chunks)
                status, status_line = _parse_http_status(body)
                # Критерий вердикта: любой корректный HTTP-ответ = путь до сервера жив
                # (2xx/3xx/4xx/5xx — сервер ответил, значит TLS/сеть не режет). FAIL — только
                # когда ответа нет: timeout, reset/TLS-ошибка (исключения ниже), пустой ответ
                # или битая status line (status == 0). /generate_204 — удобный путь получить
                # быстрый 204, а не требование: 404/403/301 у хоста без такого эндпоинта —
                # нормальный ответ живого сервера, а не «direct не работает».
                ok = status >= 100
                if 200 <= status < 300:
                    detail = f"HTTP {status}, {received} bytes"
                elif ok:
                    detail = f"HTTP {status}, {received} bytes (ответ сервера, direct жив)"
                elif received == 0:
                    detail = "empty response, нет HTTP-статуса (direct не работает)"
                else:
                    detail = f"bad status line: {status_line[:60]!r}"
                return self._result(host, mode, strategy, ok, rtt_ms, detail, port_source=port_source)
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
        except socket.timeout:
            return self._result(host, mode, strategy, False, None, "timeout", port_source=port_source)
        except ssl.SSLError as exc:
            return self._result(
                host, mode, strategy, False, None, f"tls: {exc.__class__.__name__}", port_source=port_source
            )
        except OSError as exc:
            return self._result(
                host, mode, strategy, False, None, f"{exc.__class__.__name__}: {exc}", port_source=port_source
            )
        except Exception as exc:
            return self._result(
                host, mode, strategy, False, None, f"{type(exc).__name__}: {exc}", port_source=port_source
            )

    # ==================== пул локальных портов baseline ====================

    def _acquire_local_port(self, cfg: Any) -> int | None:
        """Свободный порт из пула [min..max] (проверяем bind), порт занимается на время пробы."""
        with self._port_lock:
            for port in range(int(cfg.probes_baseline_port_min), int(cfg.probes_baseline_port_max) + 1):
                if port in self._busy_ports:
                    continue
                checker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    checker.bind(("", port))
                except OSError:
                    continue
                finally:
                    try:
                        checker.close()
                    except Exception:
                        pass
                self._busy_ports.add(port)
                return port
        return None

    def _release_local_port(self, port: int) -> None:
        with self._port_lock:
            self._busy_ports.discard(int(port))

    # ==================== интерпретация в priors ====================

    def _interpret(self, result: dict[str, Any], askey: str | None) -> None:
        """Пишем счётчики в orch.core.priors.note_result, если модуль доступен.

        verified -> note_result(group, askey, strategy, ok); baseline ->
        note_result("net:<network_profile>", "probe", -1, ok) — копим «сеть жива».
        baseline-результат с ``port_source != "baseline_pool"`` (пул был исчерпан, проба шла
        через движок) в счётчик «сеть жива» НЕ идёт — он не про прямой путь; пишем только
        DEBUG-строку, сам результат остаётся в секции probe_results и в bus-событии.
        Модуль недоступен (ещё не собран) — тихо пропускаем, секции/события уже записаны.
        """
        try:
            from orch.core import priors as priors_mod  # type: ignore
        except Exception:
            return
        try:
            note = getattr(priors_mod, "note_result", None)
            if not callable(note):
                return
            ok = bool(result.get("ok"))
            source = _port_source(result.get("port_source"), result.get("mode"))
            if result.get("mode") == "verified" and result.get("strategy") is not None:
                group_fn = getattr(priors_mod, "group_for_host", None)
                group = str(group_fn(result.get("target")) if callable(group_fn) else result.get("target"))
                note(group, str(askey or "tls"), int(result["strategy"]), ok)
            elif result.get("mode") != "verified" and source != PORT_SOURCE_BASELINE_POOL:
                # Пул baseline-портов исчерпан: проба шла с ephemeral-портом ЧЕРЕЗ движок —
                # про прямой путь она ничего не говорит. Счётчик «сеть жива» (net:<profile>)
                # не набираем: иначе вывод «baseline работает/не работает» усилился бы
                # результатом, который baseline-изолированным не был.
                log(
                    f"Prober: baseline-проба {result.get('target')} без изоляции "
                    f"(port_source={source}) — в priors не пишем",
                    "DEBUG",
                )
            else:
                profile = DEFAULT_NETWORK_PROFILE
                try:
                    data = storage.get_json_section(storage.SECTION_PRIORS, {}) or {}
                    if isinstance(data, dict) and data.get("network_profile"):
                        profile = str(data["network_profile"])
                except Exception:
                    pass
                note(f"net:{profile}", "probe", -1, ok)
        except Exception as exc:
            log(f"Prober: priors.note_result не записан: {exc}", "DEBUG")

    # ==================== статус ====================

    def status(self) -> dict[str, Any]:
        """Для GET /api/probes/status."""
        try:
            enabled = bool(_config.get_config().probes_enabled)
        except Exception:
            enabled = False
        profile = DEFAULT_NETWORK_PROFILE
        try:
            data = storage.get_json_section(storage.SECTION_PRIORS, {}) or {}
            if isinstance(data, dict) and data.get("network_profile"):
                profile = str(data["network_profile"])
        except Exception:
            pass
        return {
            "enabled": enabled,
            "running": self.is_running(),
            "last_cycle": self._last_cycle,
            "targets_probed": self._targets_probed,
            "network_profile": profile,
        }


__all__ = [
    "DEFAULT_BASELINE_TARGETS",
    "DEFAULT_NETWORK_PROFILE",
    "PROBE_RESULTS_CAP",
    "Prober",
    "fetch_public_ip",
    "resolve_doh",
]
