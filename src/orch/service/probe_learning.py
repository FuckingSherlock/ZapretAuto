"""Probe-driven learning v1 (docs/probe-driven-learning.md): активные пробные
пачки вместо ожидания пользовательского трафика.

Проблема, которую решает модуль: детектор движка «трафик пошёл = успех» врёт —
игровой сервер может отвергать поток, а пассивный детектор считает успех. Плюс
скорость сходимости обучения = частота переподключений приложения (игре каждая
попытка — перезаход). Проба сервиса — TLS-рукопожатие + HTTP GET — это обычное
исходящее TCP-соединение хоста, которое захватывается движком.

Ключевая идея (без дублирования механики вердиктов): проба идёт с ephemeral-портом
ЧЕРЕЗ движок, движок применяет к ней текущую стратегию-кандидат, его детекторы
выносят SUCCESS/FAIL, verdict попадает в тот же стор, что и от пользовательского
трафика (``orchestra_runner``: ``increment_history`` → settings.sqlite3 движка,
ротация/авто-LOCK отрабатывают сами). Для lua это обычное соединение хоста —
сервис НЕ пишет вердикты параллельной механикой. Собственный вердикт пробы
(любой корректный HTTP-ответ = путь жив, обрыв/timeout/RST = FAIL — образец
``direct``-пробы) — наблюдаемость: пишется в тот же ring ``probe_results``, что и
остальные пробы (mode=``"learn"``), + bus ``probe_result``.

Структура:

- ``note_verdict(askey, host, ok, strategy=None, port=None)`` — ЕДИНСТВЕННЫЙ хук
  из ``service/commands.py`` (вызов из ``_note_verdict_line``). Никогда не
  бросает и не стартует сеть: считает FAIL-стрик по hostkey
  (≥ ``trigger_fails`` FAIL за ``window_sec`` без SUCCESS между ними) и ставит
  хост в очередь пачек. Воркер стартует лениво при первом триггере.
- Пачка: воркер-тред со своим asyncio loop (по образцу ``Prober``), не более
  ``max_parallel_hosts`` пачек одновременно (проба в пачке одна за раз — это же
  глобальный предел одновременных проб), одна проба раз в ``pacing_sec`` +
  джиттер, не более ``max_attempts``. Ретраев нет: одна проба = один выстрел,
  вердикт есть вердикт (timeout пробы — ``[probes].timeout_sec``).
- Ранний выход по событию LOCK того же hostkey (штатное bus-событие ``lock``),
  останов по рестарту движка (bus ``status``, смена pid): пачка останавливается,
  хост переставляется в очередь.
- Безопасность: exclude-лист (``[probes.learning].exclude`` + ``exclude_file``,
  захардкоженный минимум античитов; совпадение по suffix), кулдаун
  ``cooldown_sec`` на хост после пачки независимо от результата, жёсткий
  почасовой бюджет ``hourly_budget`` (исчерпание — строкой в лог, не молча),
  DoH-резолв перед пачкой (системный DNS может быть спуфлен, docs/dns-policy.md):
  DoH недоступен → пачка откладывается, не запускается.
- Цели: только TLS-хосты (TCP 443) — UDP/QUIC-цели пробой не покрываются
  (proprietary-протокол синтезировать нельзя), там остаётся пассивное обучение.

Наблюдаемость: строки ``[LEARN-PROBE] host — пачка N проб, итог …`` в лог/UI с
``kind="learn_probe"`` (тот же контракт SSE, что у ``direct``-решений),
счётчики — ``status()`` (для ``/api/probes/status``).

Модуль никогда не падает: все исключения ловятся и логируются.
"""

from __future__ import annotations

import asyncio
import queue
import random
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any

from orch.infra import config as _config
from orch.infra import storage
from orch.infra.logger import log
from orch.service.events import EventBus
from orch.service.events import bus as default_bus
from orch.service.probes import PORT_SOURCE_EPHEMERAL
from orch.service.probes import PROBE_RESULTS_CAP
from orch.service.probes import Prober

# kind строк [LEARN-PROBE] в SSE-событии log (контракт как у direct-решений).
KIND_LEARN_PROBE = "learn_probe"

# mode результатов проб обучения в ring probe_results (отличие от
# baseline/verified регулярного пробера).
MODE_LEARN = "learn"

# Захардкоженный минимум exclude-листа (config.toml [probes.learning].exclude
# добавляется к нему, а не заменяет). Античиты: активные TLS-пробы по ним —
# риск бана со стороны антибота.
HARDCODED_EXCLUDE: tuple[str, ...] = (
    "eaanticheat.ac.ea.com",
    "ac.ea.com",
    "easyanticheat.games",
    "battleeye.com",
)

# Пауза между попытками DoH-резолва в начале пачки и максимум откладываний
# пачки по недоступному DoH, прежде чем хост уходит из очереди со строкой в лог.
_DOH_RETRY_SEC = 20.0
_DOH_MAX_TRIES = 3
_MAX_DEFERRALS = 3

# Период обновления кэша exclude_file и шаг основного цикла воркера.
_EXCLUDE_CACHE_SEC = 60.0
_TICK_SEC = 0.2


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm_host(host: Any) -> str:
    """Нормализация hostkey как везде в сервисе: lower, strip, rstrip '.'."""
    return str(host or "").strip().lower().rstrip(".")


def _is_domain_host(host: str) -> bool:
    """True для цели, пригодной к TLS-пробе: домен, не IP и не UDP-ключ.

    UDP-ключи движка (``udp 103.3.0.0``, подсети, «UDP x.x.x.x»), голые IP и
    локальные адреса пробой не покрываются — там синтезировать осмысленную
    пробу нельзя (docs/probe-driven-learning.md, «Что покрывается»).
    """
    if not host or " " in host or ":" in host:
        return False
    if host.replace(".", "").isdigit():  # IPv4 / подсеть вида 103.3.0.0
        return False
    if host.startswith(("udp ", "UDP ")):
        return False
    return "." in host  # домен обязан содержать точку


class ProbeLearning:
    """Очередь пробных пачек + воркер. Старт/стоп идемпотентны, never-throw.

    Транспорт и DoH — переиспользуется ``Prober`` (``_probe``/``resolve_doh``):
    та же семантика вердикта «любой HTTP-статус = путь жив» и тот же DoH-резолв,
    отдельной копии сокетного кода здесь нет.
    """

    def __init__(self, bus: EventBus | None = None) -> None:
        self._bus = bus if bus is not None else default_bus
        # Транспорт проб: Prober без своего потока (используем только
        # resolve_doh/_probe). Точки подмены в тестах: _wrap_tls/_target_port
        # и monkeypatch resolve_doh — как в test_probes.py.
        self._prober = Prober(bus=self._bus)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscriber: queue.Queue | None = None
        # FAIL-стрики: host -> deque[ts последнего FAIL] (ok чистит).
        self._fails: dict[str, deque[float]] = {}
        self._fail_ports: dict[str, int] = {}
        # Очередь пачек (host, port) + защита от дублей.
        self._queue: deque[tuple[str, int]] = deque()
        self._queued: set[str] = set()
        # Активные пачки: host -> состояние (стоп-флаг, причина).
        self._active: dict[str, dict[str, Any]] = {}
        # Ссылки на задачи пачек (asyncio держит только колбэки — без ссылки
        # задача может быть собрана GC; снимаются в _batch_wrapper).
        self._tasks: set[asyncio.Task] = set()
        # Кулдауны: host -> epoch «не раньше».
        self._cooldown: dict[str, float] = {}
        # Откладывания по DoH: host -> счётчик подряд.
        self._deferrals: dict[str, int] = {}
        # Старты пачек за последний час (почасовой бюджет).
        self._budget_marks: deque[float] = deque()
        # pid движка из bus-событий status (детект рестарта).
        self._engine_pid: int | None = None
        self._status_seen = False
        # Кэш exclude_file.
        self._exclude_extra: tuple[str, ...] = ()
        self._exclude_read_at = 0.0
        # Счётчики для status().
        self._stats: dict[str, int] = {
            "batches_started": 0,
            "batches_finished_lock": 0,
            "batches_exhausted": 0,
            "batches_stopped_restart": 0,
            "batches_budget_dropped": 0,
            "batches_deferred_doh": 0,
            "batches_dropped_doh": 0,
            "batches_skipped_exclude": 0,
            "batches_skipped_direct_ok": 0,
            "batches_skipped_parked": 0,
            "probes_sent": 0,
            "probes_ok": 0,
        }

    # ==================== конфиг ====================

    @staticmethod
    def _settings() -> Any:
        """Пробует прочитать [probes.learning]; на любой проблеме — дефолты."""
        defaults = {
            "enabled": True,
            "trigger_fails": 3,
            "window_sec": 120,
            "pacing_sec": 1.5,
            "max_attempts": 40,
            "cooldown_sec": 900,
            "max_parallel_hosts": 2,
            "hourly_budget": 30,
            "exclude": (),
            "exclude_file": "",
            "timeout_sec": 5,
        }
        try:
            cfg = _config.get_config()
            return {
                "enabled": bool(getattr(cfg, "probes_learning_enabled", True)),
                "trigger_fails": max(1, int(getattr(cfg, "probes_learning_trigger_fails", 3))),
                "window_sec": max(5, int(getattr(cfg, "probes_learning_window_sec", 120))),
                "pacing_sec": max(0.05, float(getattr(cfg, "probes_learning_pacing_sec", 1.5))),
                "max_attempts": max(1, int(getattr(cfg, "probes_learning_max_attempts", 40))),
                "cooldown_sec": max(0, int(getattr(cfg, "probes_learning_cooldown_sec", 900))),
                "max_parallel_hosts": max(1, int(getattr(cfg, "probes_learning_max_parallel_hosts", 2))),
                "hourly_budget": max(1, int(getattr(cfg, "probes_learning_hourly_budget", 30))),
                "exclude": tuple(getattr(cfg, "probes_learning_exclude", ()) or ()),
                "exclude_file": str(getattr(cfg, "probes_learning_exclude_file", "") or ""),
                "timeout_sec": max(1, int(getattr(cfg, "probes_timeout_sec", 5))),
            }
        except Exception:
            return dict(defaults)

    # ==================== exclude-лист ====================

    def _exclude_suffixes(self) -> tuple[str, ...]:
        """Полный exclude-лист: захардкоженный минимум + config + exclude_file.

        ``exclude_file`` перечитывается раз в ``_EXCLUDE_CACHE_SEC`` (файл
        пользователя, может меняться на живом сервисе). Битый/отсутствующий файл
        — пустой вклад, чтение повторится через кэш-период.
        """
        cfg = self._settings()
        now = time.time()
        extra = self._exclude_extra
        if str(cfg["exclude_file"]) and now - self._exclude_read_at > _EXCLUDE_CACHE_SEC:
            self._exclude_read_at = now
            extra = self._read_exclude_file(str(cfg["exclude_file"]))
            self._exclude_extra = extra
        return HARDCODED_EXCLUDE + tuple(str(item).strip().lower() for item in cfg["exclude"]) + extra

    @staticmethod
    def _read_exclude_file(path: str) -> tuple[str, ...]:
        """Домены из файла (один на строку, ``#`` — комментарий). Never-throw."""
        try:
            with open(path, "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except Exception:
            return ()
        result = []
        for line in lines:
            text = _norm_host(line.split("#", 1)[0])
            if text and text not in result:
                result.append(text)
        return tuple(result)

    def _is_excluded(self, host: str) -> bool:
        """Совпадение по suffix: ``x.eaanticheat.ac.ea.com`` накрыт ``ac.ea.com``."""
        for suffix in self._exclude_suffixes():
            if host == suffix or host.endswith("." + suffix):
                return True
        return False

    # ==================== хук вердиктов (FAIL-стрик) ====================

    def note_verdict(
        self,
        askey: Any,
        host: Any,
        ok: bool,
        strategy: int | None = None,
        port: int | None = None,
    ) -> None:
        """Один вердикт движка/раннера по цели. НИКОГДА не бросает.

        Вызывается из reader-треда движка (``commands._note_verdict_line``) на
        каждую строку вердикта, поэтому обязан быть быстрым и тихим. Считает
        FAIL-стрик по hostkey: ≥ ``trigger_fails`` FAIL за ``window_sec`` без
        SUCCESS между ними → хост ставится в очередь пробной пачки (если
        пригоден к пробе и не под кулдауном). SUCCESS сбрасывает стрик.
        """
        try:
            norm = _norm_host(host)
            askey_norm = str(askey or "").strip().lower()
            # v1: пробуем только TLS-хосты (TCP 443); http/quic/udp-ключи и
            # исключённые домены даже стрик не копят.
            if askey_norm != "tls" or not _is_domain_host(norm) or self._is_excluded(norm):
                return
            settings = self._settings()
            if not bool(settings["enabled"]):
                return
            now = time.time()
            with self._lock:
                if not ok:
                    streak = self._fails.setdefault(norm, deque())
                    streak.append(now)
                    window = float(settings["window_sec"])
                    while streak and streak[0] < now - window:
                        streak.popleft()
                    self._fail_ports.setdefault(norm, int(port) if port else 443)
                    if len(streak) < int(settings["trigger_fails"]):
                        return
                    # Стрик достигнут: чистим и ставим в очередь.
                    self._fails.pop(norm, None)
                    self._enqueue_locked(norm, now)
                else:
                    self._fails.pop(norm, None)
        except Exception as exc:
            log(f"probe-learning: note_verdict не отработал: {exc}", "DEBUG")

    def note_unlock(self, host: Any) -> None:
        """Триггер по bus-событию ``unlock`` (авто-семантика UNLOCK/AUTO-UNLOCK/RESET).

        Ручной user-unlock из UI по этому пути не приходит (он не проходит через
        unlock-колбэк раннера). Те же ворота, что у FAIL-стрика: пригодность к
        пробе, кулдаун, отсутствие в очереди.
        """
        try:
            norm = _norm_host(host)
            if not _is_domain_host(norm) or self._is_excluded(norm):
                return
            settings = self._settings()
            if not bool(settings["enabled"]):
                return
            now = time.time()
            with self._lock:
                self._enqueue_locked(norm, now)
        except Exception as exc:
            log(f"probe-learning: note_unlock не отработал: {exc}", "DEBUG")

    def _enqueue_locked(self, host: str, now: float) -> None:
        """Постановка в очередь (под ``self._lock``): дубли и кулдаун отсеивает."""
        if host in self._queued:
            return
        if float(self._cooldown.get(host) or 0) > now:
            return
        if host in self._active:
            return
        port = int(self._fail_ports.get(host) or 443)
        self._queue.append((host, port))
        self._queued.add(host)
        log(f"[LEARN-PROBE] {host} — FAIL-стрик/unlock, хост в очередь пробной пачки", "DEBUG")
        # Ленивый старт воркера: без вердиктов модуль никого не держит.
        self._start_locked()

    def _start_locked(self) -> None:
        """Стартует воркер, если ещё не работает (под ``self._lock``)."""
        if self._thread is not None and self._thread.is_alive():
            return
        if not bool(self._settings()["enabled"]):
            log("probe-learning: выключен ([probes.learning].enabled=false)", "INFO")
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._thread_main, name="orch-learn-probe", daemon=True)
        self._thread.start()

    # ==================== жизненный цикл ====================

    def start(self) -> None:
        """Явный старт воркера (идемпотентен, never-throw)."""
        try:
            with self._lock:
                self._start_locked()
        except Exception as exc:
            log(f"probe-learning: start не отработал: {exc}", "ERROR")

    def stop(self) -> None:
        """Останавливает воркер и активные пачки (join с таймаутом, идемпотентен)."""
        try:
            with self._lock:
                self._stop.set()
                for state in self._active.values():
                    state["stop"].set()
                    if not state.get("reason"):
                        state["reason"] = "shutdown"
                thread = self._thread
                self._thread = None
                self._queued.clear()
                self._queue.clear()
        except Exception:
            thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=10.0)
        self._unsubscribe()

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    def _subscribe(self) -> None:
        """Подписка на шину: lock (ранний выход пачки), unlock (триггер),
        status (детект рестарта движка). Остальные события игнорируются."""
        try:
            if self._subscriber is None:
                self._subscriber = self._bus.subscribe()
        except Exception as exc:
            log(f"probe-learning: подписка на шину не удалась: {exc}", "DEBUG")

    def _unsubscribe(self) -> None:
        try:
            if self._subscriber is not None:
                self._bus.unsubscribe(self._subscriber)
        except Exception:
            pass
        self._subscriber = None

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        with self._lock:
            self._loop = loop
        self._subscribe()
        try:
            loop.run_until_complete(self._main_loop())
            # Активные пачки видят стоп-флаги и сворачиваются (текущая проба —
            # не дольше timeout+2 c); даём им додождаться, чтобы loop.close()
            # не уничтожал живые задачи.
            loop.run_until_complete(self._drain_tasks())
        except Exception as exc:
            log(f"probe-learning: воркер завершился с ошибкой: {exc}", "ERROR")
        finally:
            try:
                loop.close()
            except Exception:
                pass
            with self._lock:
                self._loop = None

    async def _drain_tasks(self) -> None:
        tasks = set(self._tasks)
        if tasks:
            try:
                await asyncio.wait(tasks, timeout=15.0)
            except Exception:
                pass

    async def _main_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._pump_bus()
                self._launch_queued()
            except Exception as exc:
                log(f"probe-learning: цикл воркера не отработал: {exc}", "ERROR")
            await asyncio.sleep(_TICK_SEC)

    # ==================== события шины ====================

    def _pump_bus(self) -> None:
        """Разбирает накопленные события шины (вызывается в цикле воркера)."""
        subscriber = self._subscriber
        if subscriber is None:
            return
        while True:
            try:
                event = subscriber.get_nowait()
            except Exception:
                return
            try:
                name = str(getattr(event, "event", ""))
                data = dict(getattr(event, "data", {}) or {})
                if name == "lock":
                    self._note_lock(data.get("domain"))
                elif name == "unlock":
                    self.note_unlock(data.get("domain"))
                elif name == "status":
                    self._note_status(data)
            except Exception as exc:
                log(f"probe-learning: событие шины не отработало: {exc}", "DEBUG")

    def _note_lock(self, host: Any) -> None:
        """LOCK по hostkey — успех: активная пачка этого хоста останавливается."""
        norm = _norm_host(host)
        if not norm:
            return
        with self._lock:
            state = self._active.get(norm)
            if state is not None and not state["stop"].is_set():
                state["reason"] = "lock"
                state["stop"].set()
                log(f"[LEARN-PROBE] {norm} — LOCK, пачка останавливается с успехом", "INFO")

    def _note_status(self, data: dict[str, Any]) -> None:
        """Смена pid движка (bus status) = рестарт: пачки прерываются.

        Хосты прерванных пачек переставляются в очередь (если движок снова
        поднялся); кулдаун на прерванную рестартом пачку не ставится — она не
        завершилась, а была прервана (docs: «рестарт останавливает пачку и
        переставляет её в очередь»).
        """
        try:
            pid_raw = data.get("pid")
            pid = int(pid_raw) if pid_raw is not None else None
        except (TypeError, ValueError):
            pid = None
        with self._lock:
            prev = self._engine_pid
            self._engine_pid = pid
            if not self._status_seen:
                self._status_seen = True
                return
        if pid == prev:
            return
        interrupted: list[tuple[str, int]] = []
        with self._lock:
            for host, state in self._active.items():
                if not state["stop"].is_set():
                    state["reason"] = "restart"
                    state["stop"].set()
                interrupted.append((host, int(self._fail_ports.get(host) or 443)))
        if interrupted:
            hosts = ", ".join(host for host, _port in interrupted)
            self._learn_log(f"[LEARN-PROBE] рестарт движка — пачки прерваны: {hosts}")
            if pid is not None:
                with self._lock:
                    for host, port in interrupted:
                        if host not in self._queued:
                            self._queue.appendleft((host, port))
                            self._queued.add(host)

    # ==================== запуск пачек из очереди ====================

    def _launch_queued(self) -> None:
        """Стартует пачки из очереди, пока есть свободные слоты (в цикле воркера)."""
        max_parallel = int(self._settings()["max_parallel_hosts"])
        while True:
            with self._lock:
                if self._stop.is_set() or len(self._active) >= max_parallel or not self._queue:
                    return
                host, port = self._queue.popleft()
                self._queued.discard(host)
                state: dict[str, Any] = {"stop": threading.Event(), "reason": None, "started": time.time()}
                self._active[host] = state
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(self._batch_wrapper(host, port, state))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            except Exception as exc:
                log(f"probe-learning: пачка {host} не стартовала: {exc}", "ERROR")
                with self._lock:
                    self._active.pop(host, None)

    async def _batch_wrapper(self, host: str, port: int, state: dict[str, Any]) -> None:
        try:
            await self._run_batch(host, port, state)
        except Exception as exc:
            log(f"probe-learning: пачка {host} упала (не роняем воркер): {exc}", "ERROR")
        finally:
            with self._lock:
                self._active.pop(host, None)

    # ==================== пачка ====================

    async def _run_batch(self, host: str, port: int, state: dict[str, Any]) -> None:
        """Одна пробная пачка по хосту: ворота → DoH → пробы с пейсингом.

        Вердикт каждой пробы — «любой корректный HTTP-ответ = путь жив»
        (``Prober._probe``). Ретраев нет: одна проба = один выстрел. Собственный
        вердикт — только наблюдаемость; обучение делает движок, видя пробу как
        обычное соединение хоста.
        """
        settings = self._settings()
        # Ворота. Каждое отклонение видно строкой — скрытых отсечек нет.
        if self._is_excluded(host):
            self._bump("batches_skipped_exclude")
            self._learn_log(f"[LEARN-PROBE] {host} — в exclude-листе, пачка не запускается")
            return
        direct_mode = self._direct_ok_mode(host)
        if direct_mode is not None:
            self._bump("batches_skipped_direct_ok")
            self._learn_log(
                f"[LEARN-PROBE] {host} — цель в direct_ok (mode={direct_mode}), учиться пробами не нужно"
            )
            return
        if self._is_parked(host):
            self._bump("batches_skipped_parked")
            self._learn_log(f"[LEARN-PROBE] {host} — цель запаркована, пачка не запускается")
            return
        # DoH-резолв: системный DNS может быть спуфлен (docs/dns-policy.md) —
        # проба «вслепую» по подменённому IP тестировала бы чужой эндпоинт.
        ip = await self._resolve_with_retries(host, state)
        if ip is None:
            await self._defer_batch(host, port)
            return
        # Бюджет берём только когда пачка реально стартует (отложенные по DoH
        # его не тратят). Исчерпание — жёсткое и видимое строкой.
        if not self._take_budget():
            self._bump("batches_budget_dropped")
            budget = int(settings["hourly_budget"])
            self._learn_log(
                f"[LEARN-PROBE] {host} — почасовой бюджет пачек исчерпан ({budget}/час), "
                f"пачка не запускается"
            )
            return
        with self._lock:
            self._deferrals.pop(host, None)
            self._bump("batches_started")
        self._learn_log(f"[LEARN-PROBE] {host} — пачка запущена (ip={ip}, порт {port})")

        max_attempts = int(settings["max_attempts"])
        pacing = float(settings["pacing_sec"])
        timeout = int(settings["timeout_sec"])
        attempts = 0
        ok_count = 0
        reason = "exhausted"
        while attempts < max_attempts and not state["stop"].is_set() and not self._stop.is_set():
            attempts += 1
            result = await self._probe_once(host, port, timeout)
            if bool(result.get("ok")):
                ok_count += 1
            self._record_probe(host, result, attempts)
            if attempts >= max_attempts:
                break
            # Пауза между пробами: pacing + джиттер, прерываемая стоп-флагами.
            await self._sleep_interruptible(pacing + random.uniform(0.0, pacing / 2.0), state)
        stopped_reason = state.get("reason")
        if self._stop.is_set():
            reason = "shutdown"
        elif stopped_reason == "lock":
            reason = "LOCK"
            self._bump("batches_finished_lock")
        elif stopped_reason == "restart":
            reason = "рестарт движка"
            self._bump("batches_stopped_restart")
        elif attempts >= max_attempts:
            reason = "попытки исчерпаны"
            self._bump("batches_exhausted")
        # Кулдаун после завершённой пачки — независимо от результата; пачка,
        # прерванная рестартом, кулдаун не получает (она не завершилась).
        if reason not in ("рестарт движка", "shutdown"):
            with self._lock:
                self._cooldown[host] = time.time() + float(settings["cooldown_sec"])
        summary = (
            f"[LEARN-PROBE] {host} — пачка {attempts} проб, итог: {reason}, "
            f"живых ответов {ok_count}/{attempts}"
        )
        self._learn_log(summary)
        if stopped_reason == "restart":
            with self._lock:
                if host not in self._queued and host not in self._active:
                    self._queue.appendleft((host, port))
                    self._queued.add(host)

    async def _probe_once(self, host: str, port: int, timeout: int) -> dict[str, Any]:
        """Одна проба (один выстрел, ретраев нет): ephemeral-порт, через движок."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._prober._probe, host, MODE_LEARN, None, None, int(port)),
                timeout=timeout + 2,
            )
        except asyncio.TimeoutError:
            return self._result(host, False, "timeout")
        except Exception as exc:
            return self._result(host, False, f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _result(host: str, ok: bool, detail: str) -> dict[str, Any]:
        """Результат пробы обучения — форма записей ring probe_results."""
        return {
            "ts": time.time(),
            "target": str(host),
            "mode": MODE_LEARN,
            "ok": bool(ok),
            "rtt_ms": None,
            "detail": str(detail)[:300],
            "strategy": None,
            "port_source": PORT_SOURCE_EPHEMERAL,
            "kind": KIND_LEARN_PROBE,
        }

    def _record_probe(self, host: str, result: dict[str, Any], attempt: int) -> None:
        """Пробный вердикт — в тот же ring probe_results + bus (наблюдаемость)."""
        with self._lock:
            self._bump("probes_sent")
            if result.get("ok"):
                self._bump("probes_ok")
        try:
            existing = storage.get_json_section(storage.SECTION_PROBE_RESULTS, [])
            if not isinstance(existing, list):
                existing = []
            existing.append(dict(result))
            storage.set_json_section(storage.SECTION_PROBE_RESULTS, existing[-PROBE_RESULTS_CAP:])
        except Exception as exc:
            log(f"probe-learning: результат пробы {host} не записался: {exc}", "DEBUG")
        try:
            self._bus.publish("probe_result", dict(result))
        except Exception:
            pass
        log(
            f"[LEARN-PROBE] {host} — проба {attempt}: {'жив' if result.get('ok') else 'FAIL'} "
            f"({result.get('detail')})",
            "DEBUG",
        )

    async def _resolve_with_retries(self, host: str, state: dict[str, Any]) -> str | None:
        """DoH-резолв хоста с несколькими попытками; None — DoH недоступен."""
        for _ in range(_DOH_MAX_TRIES):
            if state["stop"].is_set() or self._stop.is_set():
                return None
            try:
                ip = self._prober.resolve_doh(host)
            except Exception:
                ip = None
            if ip:
                return str(ip)
            await self._sleep_interruptible(_DOH_RETRY_SEC, state)
        return None

    async def _defer_batch(self, host: str, port: int) -> None:
        """DoH недоступен — пачка откладывается (не запускается)."""
        with self._lock:
            count = int(self._deferrals.get(host, 0)) + 1
            self._deferrals[host] = count
            self._bump("batches_deferred_doh")
        if count >= _MAX_DEFERRALS:
            with self._lock:
                self._deferrals.pop(host, None)
                self._bump("batches_dropped_doh")
            self._learn_log(
                f"[LEARN-PROBE] {host} — DoH недоступен, {_MAX_DEFERRALS} откладывания подряд: "
                f"хост уходит из очереди (триггер вернёт его при новом FAIL-стрике)"
            )
            return
        self._learn_log(f"[LEARN-PROBE] {host} — DoH недоступен, пачка откладывается ({count})")
        with self._lock:
            if host not in self._queued:
                self._queue.appendleft((host, port))
                self._queued.add(host)

    async def _sleep_interruptible(self, seconds: float, state: dict[str, Any]) -> None:
        """Сон с прерыванием по стоп-флагам пачки/воркера (детект LOCK/рестарта)."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if state["stop"].is_set() or self._stop.is_set():
                return
            await asyncio.sleep(_TICK_SEC)

    # ==================== ворота-хелперы ====================

    @staticmethod
    def _direct_ok_mode(host: str) -> str | None:
        """Цель в direct_ok не учится пробами: ``direct`` — работает напрямую,
        ``fallback`` — обучение приостановлено (docs/direct-fallback.md)."""
        try:
            from orch.core import direct

            return direct.get_mode(host)
        except Exception:
            return None

    @staticmethod
    def _is_parked(host: str) -> bool:
        """Цель запаркована (ParkManager) — пачка бессмысленна."""
        try:
            parked = storage.get_json_section(storage.SECTION_PARKED, {}) or {}
            if not isinstance(parked, dict):
                return False
            entry = parked.get(host)
            if not isinstance(entry, dict):
                return False
            return float(entry.get("until") or 0) > time.time()
        except Exception:
            return False

    def _take_budget(self) -> bool:
        """Одна пачка из почасового бюджета (скользящее окно 3600 c)."""
        budget = int(self._settings()["hourly_budget"])
        now = time.time()
        with self._lock:
            marks = self._budget_marks
            while marks and marks[0] < now - 3600.0:
                marks.popleft()
            if len(marks) >= budget:
                return False
            marks.append(now)
            return True

    # ==================== наблюдаемость ====================

    def _bump(self, key: str, amount: int = 1) -> None:
        """Счётчик под локом (пишут задачи воркера, читает status из любого треда)."""
        with self._lock:
            self._stats[key] = int(self._stats.get(key, 0)) + int(amount)

    def _learn_log(self, line: str) -> None:
        """Строка решения о пробах: файл-лог + SSE ``log`` с kind=learn_probe
        (контракт ключей как у ``commands._publish_log``)."""
        log(line, "INFO")
        try:
            self._bus.publish(
                "log",
                {"ts": _now_iso(), "line": line, "pid": None, "proc": None, "kind": KIND_LEARN_PROBE},
            )
        except Exception:
            pass

    def status(self) -> dict[str, Any]:
        """Состояние и счётчики (для ``/api/probes/status``)."""
        try:
            enabled = bool(self._settings()["enabled"])
        except Exception:
            enabled = False
        now = time.time()
        with self._lock:
            return {
                "enabled": enabled,
                "running": self.is_running(),
                "queued": len(self._queue),
                "active": len(self._active),
                "cooldown": sum(1 for until in self._cooldown.values() if until > now),
                **dict(self._stats),
            }


# ─────────────────────────────────────────────────────────────────────────
# Singleton + хук для service/commands.py
# ─────────────────────────────────────────────────────────────────────────

_learner: ProbeLearning | None = None
_singleton_lock = threading.Lock()


def get_learner() -> ProbeLearning:
    """Singleton-воркер (лениво создаётся, конфиг читается при работе)."""
    global _learner
    with _singleton_lock:
        if _learner is None:
            _learner = ProbeLearning()
        return _learner


def note_verdict(askey: Any, host: Any, ok: bool, strategy: int | None = None, port: int | None = None) -> None:
    """Хук для ``commands._note_verdict_line``: один вердикт цели → FAIL-стрик.

    Единственная точка интеграции с сервисом. Никогда не бросает.
    """
    try:
        get_learner().note_verdict(askey, host, ok, strategy, port)
    except Exception as exc:
        log(f"probe-learning: note_verdict не отработал: {exc}", "DEBUG")


def _reset_for_tests() -> None:
    """Тестовый хелпер: останавливает и выбрасывает singleton."""
    global _learner
    with _singleton_lock:
        learner = _learner
        _learner = None
    if learner is not None:
        learner.stop()


__all__ = [
    "HARDCODED_EXCLUDE",
    "KIND_LEARN_PROBE",
    "MODE_LEARN",
    "ProbeLearning",
    "get_learner",
    "note_verdict",
]
