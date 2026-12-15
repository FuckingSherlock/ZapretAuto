"""Сборочный слой сервис-слоя (REST-обвязка ядра оркестратора).

OrchestraService — единственная точка сборки для API-слоя:

- держит singleton ``OrchestraRunner`` (orch.core.orchestra_runner) и навешивает
  на него колбэки (output/lock/unlock), которые публикуют события в шину SSE;
- при ``[engines].enabled = true`` держит вместо него координатор экземпляров
  (orch.core.engine_instances: «general» + «games», docs/engine-instances.md):
  мастер-ручки start/stop/restart гасят/поднимают все, per-instance —
  один, а старые ручки (логи, обучение, whitelist, locked/blocked) работают с
  primary («general») ровно как раньше работали с единственным движком;
- сериализует операции start/stop/restart через ``_op_lock`` (их нельзя
  параллелить: runner'у нельзя одновременно «стартовать» и «останавливать»);
- повторяет фасадный контракт донора (app/feature_facades/orchestra.py),
  необходимый orch.domain.managed_lists_workflow: ASKEY_ALL,
  create_loaded_*_manager, is_default_blocked_pass_domain, add/remove_whitelist_domain;
- мутации, требующие рестарта движка, выполняют рестарт сами (это делает
  managed_lists_workflow / clear_learned_data) и возвращают ``restarted``.

Имена из zapretgui сохранены как есть (контракт). Импорты соседних пакетов
(orch.core/orch.domain/orch.infra, пишутся параллельно) сделаны отложенными —
внутри методов, по образцу донора.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orch.core.engine_instances import (
    GENERAL_INSTANCE_NAME,
    EngineInstances,
    EngineInstancesError,
    specs_from_config,
)
from orch.infra.logger import log
from orch.service.events import EventBus, bus as default_bus

if TYPE_CHECKING:  # только для аннотаций; пакет пишется параллельно
    from orch.core.orchestra_runner import OrchestraRunner

try:
    # core/process_rules.py собирается параллельным агентом. Пока модуля нет
    # (или он не импортируется) — сервис живёт без резолвера: status холостой,
    # run() → ServiceError, start()/shutdown() не падают.
    from orch.core.process_rules import ProcessRulesResolver
except Exception:  # ImportError и любые проблемы импорта параллельного модуля
    ProcessRulesResolver = None  # type: ignore[assignment]


# Максимальный хвост лога, который отдаём по API (страховка от гигантских чтений).
_MAX_LOG_TAIL_BYTES = 16 * 1024 * 1024
# Префикс лог-файла экземпляра: runner пишет orchestra_<name>_<id>.log, поэтому
# log_id не-primary экземпляра отдаём в той же форме — тогда UI (qtui/pages/logs.py,
# instance_of_log_id) узнаёт экземпляр прямо из id, а не только из поля instance.
_LOG_ID_INSTANCE_PREFIX = "orchestra_"
# Частота опроса состояния движка monitor-тредом (захват смерти вне stop).
_MONITOR_INTERVAL_SEC = 2.0
# TTL кэша workspace-статуса (проверка зеркала может быть дорогой).
_WORKSPACE_TTL_SEC = 5.0
# Период авто-unpark истёкших парковок в monitor-потоке (каждые N итераций по 2 с).
_PARK_TICK_ITERATIONS = 30  # ~60 секунд
# Debounce применения изменений direct_ok к живому движку (learned lua + restart), сек.
_DIRECT_OK_APPLY_DEBOUNCE_SEC = 5.0
# Гистерезис/кулдауны direct_ok (config.toml: [direct_ok]); дефолты дублируют AppConfig.
_DIRECT_OK_REMOVE_FAILS_DEFAULT = 3
_DIRECT_OK_READD_COOLDOWN_SEC_DEFAULT = 600.0
_DIRECT_OK_APPLY_MIN_INTERVAL_SEC_DEFAULT = 300.0
# direct-fallback (docs/direct-fallback.md): «обход хуже ничего» — сплошные FAIL
# по цели вне direct_ok. Пауза обучения короткая: это восстановление доступности,
# а не ссылка на полдня (config.toml: [direct_ok] fallback_*).
_DIRECT_OK_FALLBACK_HOLD_SEC_DEFAULT = 1800.0
_DIRECT_OK_FALLBACK_AFTER_SEC_DEFAULT = 60.0
_DIRECT_OK_FALLBACK_STREAK_DEFAULT = 12
# Максимум удвоения срока фоллбэка (сутки) — как FALLBACK_HOLD_SEC_MAX в core/direct.py.
_DIRECT_OK_FALLBACK_HOLD_SEC_MAX = 86400.0
# Как часто сервис лениво проверяет истёкшие фоллбэки: вердиктные строки идут
# потоком (одна на соединение), поход в базу на каждую не нужен.
_DIRECT_OK_FALLBACK_SCAN_SEC = 30.0
# Авто-рестарт движка после неожиданного выхода (config.toml: auto_restart_engine_on_exit):
# не более N рестартов подряд; пауза между попытками; счётчик сбрасывается, если движок
# перед смертью прожил дольше этой границы (не стартовая петля).
_AUTO_RESTART_MAX_ATTEMPTS = 3
_AUTO_RESTART_PAUSE_SEC = 5.0
_AUTO_RESTART_LIVED_RESET_SEC = 60.0
# Пороги LOCK-фейлов из [locks] config.toml (дефолты совпадают с дефолтами полей runner'а).
_LOCK_FAILS_TCP_DEFAULT = 3
_LOCK_FAILS_UDP_DEFAULT = 1
# Строки вердиктов раннера в output: "[TLS] ✗ FAIL: host:443 strategy=2 (0/1)" / "✓ SUCCESS: ...".
_VERDICT_LINE_RE = re.compile(r"\[([A-Za-z]+)\] [✗✓] (SUCCESS|FAIL): (\S+?)(?::\d+)? strategy=(\d+)")
# Наблюдения процессов (docs/process-attribution.md §4): строк "dpi desync" в логе
# по одной на соединение — это поток, поэтому пишем в БД пачками из памяти: не чаще
# чем раз в N секунд или при накоплении _PROCESS_OBS_MAX_PENDING имён.
_PROCESS_OBS_FLUSH_INTERVAL_SEC = 4.0
_PROCESS_OBS_MAX_PENDING = 64
# Предел in-memory буфера наблюдений: новые имена сверх лимита не копятся
# (страница «Процессы» и так показывает не больше storage-лимита).
_PROCESS_OBS_MAX_NAMES = 512


class ServiceError(Exception):
    """Логическая ошибка операции: API отдаёт её как 500 {ok: false, error: {...}}."""


def _now_iso() -> str:
    """Локальный ISO-таймстамп для SSE-событий лога (как в примере контракта)."""
    return datetime.now().isoformat(timespec="seconds")


def _now_hhmmss() -> str:
    """``[HH:MM:SS]`` — префикс строк лога решений (docs/direct-fallback.md)."""
    return datetime.now().strftime("%H:%M:%S")


def _norm_domain(value: Any) -> str:
    domain = str(value or "").strip().lower()
    if not domain:
        raise ServiceError("Не указан домен")
    return domain


def _proc_obs_name(name: Any) -> str:
    """Ключ наблюдения процесса: basename exe в нижнем регистре (как в storage).

    ``C:\\Apps\\Chrome.EXE`` → ``chrome.exe``: буфер в памяти обязан схлопывать имена
    так же, как PK таблицы ``process_observations``, иначе на одно и то же
    соединение в буфере появлялось бы несколько записей.
    """
    text = str(name or "").strip()
    if not text:
        return ""
    return text.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()


def _norm_strategy(value: Any) -> int:
    try:
        strategy = int(value)
    except (TypeError, ValueError):
        raise ServiceError(f"Некорректный номер стратегии: {value!r}") from None
    if strategy < 1:
        raise ServiceError(f"Некорректный номер стратегии: {strategy}")
    return strategy


def _norm_int_positive(value: Any, key: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ServiceError(f"Некорректное числовое значение настройки {key}: {value!r}") from None
    if number < 1:
        raise ServiceError(f"Настройка {key} должна быть >= 1")
    return number


def _rule_to_dict(rule: Any) -> dict[str, Any]:
    """Правило из конфига (dict из tomllib или dataclass ProcessRule) → {name, pattern, enabled}."""
    if isinstance(rule, dict):
        return {
            "name": str(rule.get("name") or "").strip(),
            "pattern": str(rule.get("pattern") or "").strip(),
            "enabled": bool(rule.get("enabled", True)),
        }
    return {
        "name": str(getattr(rule, "name", "") or "").strip(),
        "pattern": str(getattr(rule, "pattern", "") or "").strip(),
        "enabled": bool(getattr(rule, "enabled", True)),
    }


def _normalize_rule_list(value: Any) -> list[dict[str, Any]]:
    """Валидирует список правил для [[process_rules.rules]]: name + валидный regex, имена уникальны."""
    if not isinstance(value, (list, tuple)):
        raise ServiceError("[process_rules].rules должен быть списком правил (list of tables)")
    rules: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        rule = _rule_to_dict(item)
        if not rule["name"]:
            raise ServiceError("У правила отсутствует имя (name)")
        if not rule["pattern"]:
            raise ServiceError(f"У правила {rule['name']} отсутствует pattern")
        try:
            re.compile(rule["pattern"])
        except re.error as exc:
            raise ServiceError(f"Некорректный regex в правиле {rule['name']}: {exc}") from None
        if rule["name"] in seen:
            raise ServiceError(f"Дублирующееся имя правила: {rule['name']}")
        seen.add(rule["name"])
        rules.append(rule)
    return rules


def _set_runner_field_any(runner: Any, names: tuple[str, ...], value: Any) -> None:
    """Проставляет поле живому runner'у по первому существующему имени.

    В доноре (settings/dpi/commands.py::set_orchestra_setting) имя для порога
    Discord FAIL не совпадает с полем runner'а (discord_fails_for_restart vs
    discord_fails_threshold) — поэтому применяем все известные имена полей.
    """
    for name in names:
        if hasattr(runner, name):
            setattr(runner, name, value)


def _call_runner_method_or_field(runner: Any, method_name: str, field_names: tuple[str, ...], value: Any) -> None:
    """Живое применение настройки: метод runner'а, иначе первое известное поле."""
    method = getattr(runner, method_name, None)
    if callable(method):
        method(value)
        return
    _set_runner_field_any(runner, field_names, value)


class OrchestraService:
    """Сервисный слой по docs/api-contract.md поверх singleton OrchestraRunner."""

    def __init__(self, event_bus: EventBus | None = None) -> None:
        self._bus = event_bus if event_bus is not None else default_bus
        self._runner: OrchestraRunner | None = None
        self._runner_init_lock = threading.Lock()
        # Экземпляры движка (docs/engine-instances.md, фазы 1-3): координатор
        # поднимается лениво и только при [engines].enabled. None = один движок,
        # ровно как раньше (обратная совместимость при выключенной фиче).
        self._engines: EngineInstances | None = None
        self._engines_init_lock = threading.Lock()
        # Имя primary-экземпляра («general», иначе первый из спек): legacy-ручки
        # работают через него, колбэки обучения навешиваются только на него.
        self._engines_primary_name = ""
        # Runtime-тумблеры экземпляров (name → вкл/выкл). Перекрывают spec.enabled
        # и живут до перезапуска сервиса: config.toml они не правят (UI — фаза 4).
        self._engine_toggles: dict[str, bool] = {}
        # Сериализация операций жизненного цикла движка: start/stop/restart и
        # мутации, которые сами рестартуют runner, — не параллелить.
        self._op_lock = threading.Lock()
        # Config mutations not coupled to engine lifecycle (e.g. probes) also
        # share the config.toml read/modify/write sequence and temporary file.
        self._config_write_lock = threading.Lock()
        # Мелкая блокировка только на phase/сигнатуру статуса: status() не должен
        # вставать на время длинного start().
        self._state_lock = threading.Lock()
        self._phase = "stopped"
        self._last_status_signature = ""
        # Фасадный кэш донора ( OrchestraFeature._direct_*_by_askey ): срезы,
        # которые workflow возвращают в режиме «без живых менеджеров».
        self._direct_locked_by_askey: dict[str, dict[str, int]] = {}
        self._direct_blocked_by_askey: dict[str, dict[str, list[int]]] = {}
        self._workspace_cache: tuple[float, dict[str, Any]] | None = None
        self._monitor_started = False
        # Подсистемы проб/парковки (docs/probes-and-priors.md): стартуют из start(),
        # останавливаются в shutdown(); при выключенных фичах — None, поведение как раньше.
        self._lifecycle_lock = threading.Lock()
        self._started = False
        self._prober: Any = None
        self._park_manager: Any = None
        # DNS-политика (docs/dns-policy.md): детектор [DNS-MISMATCH] + пиннинг DoH.
        self._dns_policy: Any = None
        # Резолвер process rules (core/process_rules.py, параллельный агент):
        # None, когда фича выключена или модуль ещё не собран.
        self._process_resolver: Any = None
        self._park_tick_counter = 0
        # direct_ok (direct-first): first-sight baseline-пробы новых хостов (дедуп в памяти)
        # и очередь применения изменений learned lua к живому движку (debounce).
        self._first_probe_lock = threading.Lock()
        self._first_probe_seen: set[str] = set()
        self._direct_ok_lock = threading.Lock()
        self._direct_ok_queue: list[str] = []
        self._direct_ok_timer: threading.Timer | None = None
        # Гистерезис снятия direct_ok: подряд идущие FAIL по ключу (askey, host);
        # SUCCESS по тому же ключу счётчик сбрасывает. Кулдаун ре-адда:
        # host -> monotonic-момент, до которого first-sight проба не запускается.
        self._direct_ok_fail_counts: dict[tuple[str, str], int] = {}
        self._direct_ok_readd_after: dict[str, float] = {}
        # Гистерезис фоллбэка «обход хуже ничего»: цель вне direct_ok, сплошные FAIL
        # без единого SUCCESS. host -> {"count", "first_mono", "askey"}; SUCCESS по
        # любой цели сбрасывает счётчик.
        self._fallback_streaks: dict[str, dict[str, Any]] = {}
        # Ленивая проверка срока direct-fallback (monotonic-момент последнего скана).
        self._direct_ok_fallback_scan_at: float | None = None
        # Коалсинг рестартов: monotonic-момент последнего direct_ok-рестарта движка
        # (только инициированного _flush_direct_ok_changes, остальные пути не трогаем).
        self._direct_ok_last_restart_at: float | None = None
        # Авто-рестарт движка (config auto_restart_engine_on_exit): флаг user-инициированной
        # остановки (engine_stop → True, engine_start/engine_restart → False, guard _state_lock),
        # наблюдения monitor-треда и счётчик подряд идущих авто-рестартов.
        self._engine_stop_requested = False
        self._engine_was_running = False
        self._engine_running_since: float | None = None
        self._auto_restart_attempts = 0
        self._auto_restart_gave_up = False
        # Single-flight verify workspace-статуса (stale-while-revalidate): не более
        # одного одновременного verify, sha256 зеркала не блокирует event loop SSE.
        self._workspace_refresh_lock = threading.Lock()
        self._workspace_refreshing = False
        # Наблюдения процессов для страницы «Процессы» (docs/process-attribution.md §4):
        # буфер name → {pid, connections, last_ts} в памяти + monotonic-момент последнего
        # сброса в БД. Строк "dpi desync" столько же, сколько соединений, поэтому в sqlite
        # пишем пачками (_PROCESS_OBS_FLUSH_INTERVAL_SEC / _PROCESS_OBS_MAX_PENDING).
        self._proc_obs_lock = threading.Lock()
        self._proc_obs_pending: dict[str, dict[str, Any]] = {}
        self._proc_obs_last_flush = time.monotonic()
        # Автообнаружение игровых серверов (docs/probe-driven-learning.md §5):
        # коллектор создаётся лениво при первой нужной строке лога и живёт до
        # конца процесса; фича выключена (нет [game].processes) — nil-поведение.
        self._game_collector_obj: Any = None

    # ==================== singleton ====================

    def ensure_runner(self) -> OrchestraRunner:
        """Лениво создаёт singleton runner'а и навешивает SSE-колбэки.

        При ``[engines].enabled`` singleton — это primary-экземпляр координатора
        («general»): все старые ручки продолжают работать через него.
        """
        if self._runner is not None:
            return self._runner
        with self._runner_init_lock:
            if self._runner is None:
                engines = self._ensure_engines()
                if engines is not None:
                    self._runner = engines.primary
                    self._start_monitor()
                    return self._runner
                from orch.core.orchestra_runner import OrchestraRunner

                runner = OrchestraRunner()
                # Колбэки приходят из reader-треда движка: publish тут
                # неблокирующий (см. events.EventBus).
                runner.set_output_callback(self._on_output)
                runner.set_lock_callback(self._on_lock)
                runner.set_unlock_callback(self._on_unlock)
                self._runner = runner
                self._start_monitor()
            return self._runner

    @property
    def bus(self) -> EventBus:
        """Шина событий, на которую подписывается SSE-эндпоинт."""
        return self._bus

    # ==================== жизненный цикл подсистем (пробы/парковка) ====================

    def start(self) -> None:
        """Старт фоновых подсистем сервиса: monitor, ParkManager (priors) и Prober (probes).

        Идемпотентен. При выключенных в config.toml фичах (probes.enabled / priors.enabled)
        соответствующие подсистемы не создаются — поведение сервиса как раньше.
        """
        with self._lifecycle_lock:
            if self._started:
                return
            self._started = True
            self._start_monitor()
            try:
                from orch.infra.config import get_config

                cfg = get_config()
            except Exception as exc:
                log(f"service.start: конфиг недоступен ({exc}), prober/parker не стартуют", "WARNING")
                cfg = None
            if cfg is not None and bool(getattr(cfg, "priors_enabled", False)):
                try:
                    from orch.core.parking import ParkManager

                    self._park_manager = ParkManager()
                except Exception as exc:
                    log(f"service.start: ParkManager не создан: {exc}", "ERROR")
            if cfg is not None and bool(getattr(cfg, "probes_enabled", False)):
                try:
                    from orch.service.probes import Prober

                    self._prober = Prober(bus=self._bus)
                    self._prober.start()
                except Exception as exc:
                    log(f"service.start: Prober не стартовал: {exc}", "ERROR")
                    self._prober = None
            if cfg is not None and bool(getattr(cfg, "dns_enabled", False)):
                try:
                    from orch.core import dns_policy

                    # Пиннинг DoH→ipset пока не отдаётся движку (docs/dns-policy.md,
                    # развилка профилей) — HUP-колбэк не нужен, только детектор.
                    self._dns_policy = dns_policy.start_default(bus=self._bus)
                except Exception as exc:
                    log(f"service.start: DnsPolicy не стартовал: {exc}", "ERROR")
                    self._dns_policy = None
            if cfg is not None and bool(getattr(cfg, "process_rules_enabled", False)):
                try:
                    resolver = self._build_process_resolver()
                    if resolver is not None:
                        resolver.start()
                        self._process_resolver = resolver
                except Exception as exc:
                    log(f"service.start: ProcessRulesResolver не стартовал: {exc}", "ERROR")
                    self._process_resolver = None

    def shutdown(self) -> None:
        """Остановка подсистем сервиса и движка; вызывается из app.py при выходе.

        Порядок: подсистемы (prober/resolver) → runner (как engine_stop) →
        ghost-очистка осиротевших winws2 (наш exe; чужие процессы не трогаем) →
        flush locked-стора. Ошибки глотаются с логом: shutdown не должен падать.
        """
        # App закрывается: авто-рестарт не должен поднимать движок за спиной у выхода.
        self._set_engine_stop_requested(True)
        with self._lifecycle_lock:
            self._started = False
            prober, self._prober = self._prober, None
            resolver, self._process_resolver = self._process_resolver, None
            self._park_manager = None
        if prober is not None:
            try:
                prober.stop()
            except Exception as exc:
                log(f"service.shutdown: prober.stop упал: {exc}", "WARNING")
        if resolver is not None:
            try:
                resolver.stop()
            except Exception as exc:
                log(f"service.shutdown: process rules resolver stop упал: {exc}", "WARNING")
        try:
            from orch.core import dns_policy

            policy = dns_policy.get_policy()
            if policy.is_running():
                policy.stop()
        except Exception as exc:
            log(f"service.shutdown: dns_policy.stop упал: {exc}", "WARNING")
        runner: Any = None
        try:
            runner = self._runner if self._runner is not None else self.ensure_runner()
        except Exception as exc:
            log(f"service.shutdown: runner недоступен ({exc}), остановка движка пропущена", "WARNING")
        if runner is not None:
            acquired = False
            try:
                acquired = self._op_lock.acquire(timeout=5.0)
                if acquired and self._engine_any_running(runner):
                    log("service.shutdown: останавливаем движок", "INFO")
                    self._shutdown_stop_engine(runner)
                elif not acquired:
                    # _op_lock занят (обычно авто-рестарт в полёте): не ждём выхода app,
                    # процесс добьёт ghost-очистка ниже.
                    log("service.shutdown: _op_lock занят, runner.stop пропущен", "WARNING")
            except Exception as exc:
                log(f"service.shutdown: остановка runner не отработала: {exc}", "WARNING")
            finally:
                if acquired:
                    self._op_lock.release()
            # Даже после штатного runner.stop() могли остаться winws2 от крэша прошлой
            # сессии или процесс, не подтвердивший выход за таймаут — добираем по exe-пути.
            self._ghost_cleanup_engine(runner)
            # Гонка shutdown↔авто-рестарт: если воркер успел заспавнить движок, пока
            # _op_lock был занят, ghost-очистка убила его процесс — приводим состояние
            # runner в соответствие реальности, чтобы не остался «running» на мёртвый pid.
            try:
                if self._engine_any_running(runner):
                    reacquired = self._op_lock.acquire(timeout=5.0)
                    try:
                        if reacquired and self._engine_any_running(runner):
                            log(
                                "service.shutdown: движок успел подняться при занятом _op_lock — "
                                "останавливаем и чистим повторно",
                                "WARNING",
                            )
                            self._shutdown_stop_engine(runner)
                            self._ghost_cleanup_engine(runner)
                    finally:
                        if reacquired:
                            self._op_lock.release()
            except Exception as exc:
                log(f"service.shutdown: доводка runner после ghost-очистки не отработала: {exc}", "WARNING")
            for engine_runner in self._engine_runners(runner):
                if not bool(getattr(engine_runner, "learning_enabled", True)):
                    # Экземпляр без обучения («games»): его снапшот локи/историю
                    # общего стора не перетирает (docs/engine-instances.md).
                    continue
                locked_manager = getattr(engine_runner, "locked_manager", None)
                if locked_manager is None:
                    continue
                try:
                    # Немедленная запись перед выходом: flush (контракт параллельного
                    # агента), иначе его уже собранный аналог flush_history, иначе
                    # полный save().
                    flush = getattr(locked_manager, "flush", None)
                    if not callable(flush):
                        flush = getattr(locked_manager, "flush_history", None)
                    if callable(flush):
                        flush()
                    else:
                        locked_manager.save()
                except Exception as exc:
                    log(f"service.shutdown: flush locked-стора не отработал: {exc}", "WARNING")
        else:
            # Runner'а нет — путь exe всё равно берём из layout и добираем сирот.
            self._ghost_cleanup_engine(None)

    # ==================== фасадный контракт managed_lists_workflow ====================

    @property
    def ASKEY_ALL(self) -> tuple[str, ...]:
        from orch.core.blocked_strategies_manager import ASKEY_ALL as _askey_all

        return tuple(_askey_all)

    def create_loaded_blocked_manager(self) -> Any:
        """Временный (загруженный из стора) blocked-менеджер — как в доноре."""
        from orch.core.commands import create_loaded_blocked_manager as _create

        return _create()

    def create_loaded_locked_manager(self) -> Any:
        """Временный (загруженный из стора) locked-менеджер — как в доноре."""
        from orch.core.commands import create_loaded_locked_manager as _create

        return _create()

    def is_default_blocked_pass_domain(self, hostname: str) -> bool:
        from orch.core.commands import is_default_blocked_pass_domain as _is_default

        return bool(_is_default(hostname))

    def add_whitelist_domain(self, runner: Any, domain: str) -> bool:
        """Whitelist-мутация для managed_lists_workflow: регенерация + hup."""
        return bool(runner.add_to_whitelist(str(domain)))

    def remove_whitelist_domain(self, runner: Any, domain: str) -> bool:
        return bool(runner.remove_from_whitelist(str(domain)))

    def _remember_direct_locked(self, snapshot: Any) -> None:
        direct = getattr(snapshot, "direct_locked_by_askey", None)
        if direct is not None:
            self._direct_locked_by_askey = dict(direct)

    def _remember_direct_blocked(self, snapshot: Any) -> None:
        direct = getattr(snapshot, "direct_blocked_by_askey", None)
        if direct is not None:
            self._direct_blocked_by_askey = dict(direct)

    # ==================== события ====================

    def _publish(self, event: str, data: dict[str, Any]) -> None:
        self._bus.publish(event, data)

    @staticmethod
    def _process_attribution(line: str) -> tuple[int | None, str | None]:
        """pid и имя процесса-инициатора из строки лога (хвост `` pid=<N>``).

        Нужно, чтобы в логе было видно, ЧЬЁ это соединение (контракт
        ``docs/process-attribution.md`` §4). Разбор — регексом парсера лога
        (``log_parser.desync_pid``), имя — из кэша ``core/proc_names`` (TTL ~2 c,
        WinAPI-снимок процессов на строку не берётся). Импорты отложенные: слой
        service не тянет core на импорте, а поставочный движок вообще не даёт pid.
        """
        try:
            from orch.core import proc_names
            from orch.core.log_parser import desync_pid
        except Exception:  # core недоступен — лог публикуем без атрибуции
            return None, None
        pid = desync_pid(str(line or ""))
        if pid is None:
            return None, None
        return pid, proc_names.resolve(pid)

    def _publish_log(self, line: str, *, kind: str | None = None) -> tuple[int | None, str | None]:
        """Публикует строку лога в шину (SSE-событие ``log``) и отдаёт (pid, proc).

        Контракт ключей не меняется: ``ts``/``line``/``pid``/``proc`` как были.
        Необязательный ``kind`` (docs/direct-fallback.md) размечает решения о прямом
        проходе — ``direct`` | ``direct_fallback`` | ``direct_probe`` |
        ``direct_forced``; у обычных строк он ``None``.
        """
        # pid/proc — процесс-инициатор соединения (docs/process-attribution.md §4).
        # Ключи необязательны для потребителей: у поставочного движка хвоста
        # " pid=<N>" в логе нет, и оба поля равны None.
        pid, proc = self._process_attribution(line)
        self._publish(
            "log",
            {"ts": _now_iso(), "line": line, "pid": pid, "proc": proc, "kind": kind},
        )
        return pid, proc

    def _on_output(self, message: str) -> None:
        # Строка лога обучения уже содержит свой [HH:MM:SS]-префикс; ts дублируем
        # отдельным полем (контракт SSE: {"ts": ..., "line": ...}).
        line = str(message)
        pid, proc = self._publish_log(line)
        # Наблюдение процесса (для страницы «Процессы», контракт §4): только когда
        # имя известно. Пишется не в sqlite, а в буфер — строк "dpi desync" столько
        # же, сколько соединений (см. flush_process_observations).
        if proc is not None:
            try:
                self.note_process_seen(proc, pid)
            except Exception as exc:  # наблюдение не должно мешать публикации лога
                log(f"process-policies: наблюдение процесса пропущено: {exc}", "DEBUG")
            # Здесь же — автообнаружение игровых серверов (каркас,
            # docs/probe-driven-learning.md §5): процесс игры + игровой порт
            # назначения -> IP в data/lists/user/game-servers.ipset.
            try:
                self._note_game_server(proc, line)
            except Exception as exc:  # обнаружение не должно ронять разбор лога
                log(f"game-servers: обнаружение пропущено: {exc}", "DEBUG")
        # Здесь же видны SUCCESS/FAIL по хостам (строки вердиктов раннера) —
        # кормим ими ParkManager (парковка мёртвых целей).
        self._note_verdict_line(line)
        # И DNS-детектор: полные hostname из строк движка (docs/dns-policy.md).
        # Подписка на шину тоже есть, но у неё ограниченная очередь — прямой
        # вызов надёжнее и лишён вытеснения.
        try:
            from orch.core import dns_policy

            dns_policy.get_policy().note_log_line(line)
        except Exception:
            pass

    def _on_lock(self, hostname: str, strategy: int) -> None:
        self._publish("lock", {"domain": str(hostname), "strategy": int(strategy)})
        # LOCK — успех по цели: сбрасывает счётчик FAIL парковки.
        # askey выводим из locked-карт (в каком askey залочен этот host), фолбэк "tls".
        self._note_park_result(self._askey_of_locked(str(hostname)), str(hostname), True)

    def _askey_of_locked(self, host: str) -> str:
        try:
            from orch.infra import storage as _storage_mod

            for askey in _storage_mod.ORCHESTRA_ASKEYS:
                locked = _storage_mod.get_orchestra_locked_map(askey)
                if host in locked:
                    return askey
        except Exception:
            pass
        return "tls"

    def _note_verdict_line(self, line: str) -> None:
        """Парсит строку вердикта раннера ("[TLS] ✗ FAIL: host:443 strategy=2 ...").

        Кроме ParkManager (как было) здесь же хуки direct_ok (direct-first):
        first-sight baseline-проба для нового хоста и снятие direct_ok при FAIL.
        """
        try:
            match = _VERDICT_LINE_RE.search(line)
            if not match:
                return
            tag, verdict, host = match.group(1).lower(), match.group(2), match.group(3).lower()
            try:
                strategy: int | None = int(match.group(4))
            except (TypeError, ValueError):
                strategy = None
            from orch.core.blocked_strategies_manager import ASKEY_ALL, PROTO_TO_ASKEY

            askey = PROTO_TO_ASKEY.get(tag, tag if tag in ASKEY_ALL else "tls")
            host = str(host or "").strip().lower().rstrip(".")
            if not host:
                return
            # Групповой ключ группы game ([game_lock]): синтетический ключ, под
            # которым учится вся группа. Парковка и direct_ok по нему не имеют
            # смысла — это не резолвящийся хост (baseline-проба бессмысленна), а
            # direct-fallback перебил бы групповой лок preload'ом pass. Группа
            # живёт своим штатным механизмом: авто-unlock движка + предохранитель.
            try:
                from orch.core import lua_priors as _lua_priors

                if host == _lua_priors.GAME_LOCK_GROUP_KEY:
                    return
            except Exception:
                if host == "orchgame":
                    return
            ok = verdict == "SUCCESS"
            self._note_park_result(askey, host, ok)
            # direct_ok-хук не имеет права ронять reader-тред движка.
            try:
                self._note_direct_ok_verdict(askey, host, ok, strategy)
            except Exception:
                pass
            # probe-learning: счётчик FAIL-стриков для активных проб (never-throw).
            try:
                from orch.service import probe_learning

                probe_learning.note_verdict(askey, host, ok, strategy)
            except Exception:
                pass
        except Exception:
            # Хуки парковки/direct_ok не имеют права ронять reader-тред движка.
            pass

    def _note_park_result(self, askey: str, host: str, ok: bool) -> None:
        try:
            park = self._park_manager
            if park is None:
                return
            host = str(host or "").strip().lower().rstrip(".")
            if not host or self._is_skip_park_host(host):
                return
            park.note_result(askey, host, ok)
        except Exception as exc:
            log(f"ParkManager note_result не отработал: {exc}", "DEBUG")

    def _is_skip_park_host(self, host: str) -> bool:
        """Whitelist/ignored цели не паркуем."""
        try:
            from orch.core.ignored_targets import is_orchestra_ignored_target

            if is_orchestra_ignored_target(host):
                return True
        except Exception:
            pass
        try:
            for domain in self._storage().get_orchestra_whitelist_user_domains():
                if host == domain or host.endswith("." + domain):
                    return True
        except Exception:
            pass
        return False

    # ==================== direct_ok (direct-first) ====================

    def _host_in_locked_maps(self, host: str) -> bool:
        """True если host залочен в любом askey (точно или как субдомен залоченного hostkey)."""
        try:
            storage = self._storage()
            for askey in storage.ORCHESTRA_ASKEYS:
                for locked_host in storage.get_orchestra_locked_map(askey) or {}:
                    if host == locked_host or host.endswith("." + locked_host):
                        return True
        except Exception:
            pass
        return False

    @staticmethod
    def _probe_port_source(result: dict[str, Any], mode: str, *, used_pool: bool | None = None) -> str:
        """port_source результата пробы по СПЕКЕ: ``baseline_pool`` — изолированный порт
        из пула (движок эти пакеты не видит), ``ephemeral`` — обычный сокет, трафик идёт
        через движок (в т.ч. baseline-проба при исчерпании пула).

        Уже проставленное probes.py поле уважается; иначе вычисляем: точное знание
        ``used_pool`` (фолбэк-путь commands.py сам берёт порт из пула), verified — всегда
        ephemeral, иначе — порт из пула.
        """
        source = str(result.get("port_source") or "").strip().lower()
        if source in ("baseline_pool", "ephemeral"):
            return source
        if used_pool is not None:
            return "baseline_pool" if used_pool else "ephemeral"
        return "ephemeral" if str(mode).strip().lower() == "verified" else "baseline_pool"

    @staticmethod
    def _probe_is_baseline_isolated(result: dict[str, Any]) -> bool:
        """True если проба реально шла мимо движка (порт из baseline-пула)."""
        return str(result.get("port_source") or "") == "baseline_pool"

    def _probe_one_sync(self, prober: Any, host: str, mode: str) -> dict[str, Any]:
        """Синхронная одна проба через Prober: ``probe_one_sync``, если есть, иначе фолбэк на ``_probe``.

        Baseline-режим в фолбэке биндится на порт из пула Prober (движок эти пакеты не видит);
        при исчерпании пула проба идёт через движок с ephemeral-портом — результат получает
        ``port_source: "ephemeral"`` (requested mode не врёт про изоляцию).
        """
        fn = getattr(prober, "probe_one_sync", None)
        if callable(fn):
            result = dict(fn(host, mode))
            result["port_source"] = self._probe_port_source(result, mode)
            return result
        local_port = None
        used_pool: bool | None = None
        if mode == "baseline":
            try:
                from orch.infra.config import get_config

                local_port = prober._acquire_local_port(get_config())
            except Exception:
                local_port = None
            used_pool = local_port is not None
        try:
            result = dict(prober._probe(host, mode, None, local_port))
            result["port_source"] = self._probe_port_source(result, mode, used_pool=used_pool)
            return result
        finally:
            if local_port is not None:
                try:
                    prober._release_local_port(local_port)
                except Exception:
                    pass

    def _direct_ok_settings(self) -> tuple[int, float, float]:
        """(remove_fails, readd_cooldown_sec, apply_min_interval_sec) из [direct_ok] c дефолтами.

        Конфиг — файл пользователя: любое чтение не имеет права уронить reader-тред,
        поэтому исключения съедаются с откатом на дефолты.
        """
        remove_fails = _DIRECT_OK_REMOVE_FAILS_DEFAULT
        readd_cooldown = _DIRECT_OK_READD_COOLDOWN_SEC_DEFAULT
        apply_min_interval = _DIRECT_OK_APPLY_MIN_INTERVAL_SEC_DEFAULT
        try:
            from orch.infra.config import get_config

            cfg = get_config()
            remove_fails = int(getattr(cfg, "direct_ok_remove_fails", remove_fails))
            readd_cooldown = float(getattr(cfg, "direct_ok_readd_cooldown_sec", readd_cooldown))
            apply_min_interval = float(getattr(cfg, "direct_ok_apply_min_interval_sec", apply_min_interval))
        except Exception:
            pass
        # Страховочные клампы поверх конфиг-парсера (вдруг конфиг подсунули в рантайме).
        remove_fails = max(1, remove_fails)
        readd_cooldown = max(0.0, readd_cooldown)
        apply_min_interval = max(0.0, apply_min_interval)
        return remove_fails, readd_cooldown, apply_min_interval

    @staticmethod
    def _fmt_monotonic_as_hhmmss(moment_mono: float) -> str:
        """Монотонный момент → локальные HH:MM:SS (для логов кулдауна)."""
        try:
            wall = time.time() + (moment_mono - time.monotonic())
            return datetime.fromtimestamp(wall).strftime("%H:%M:%S")
        except Exception:
            return str(moment_mono)

    def _direct_ok_fallback_settings(self) -> tuple[int, float, float]:
        """(fallback_fail_streak, fallback_after_sec, fallback_hold_sec) из [direct_ok].

        Триггер фоллбэка «обход хуже ничего»: цель вне direct_ok набирает
        ``fallback_fail_streak`` FAIL подряд (без единого SUCCESS) непрерывно
        дольше ``fallback_after_sec``. ``fallback_hold_sec`` — срок паузы обучения.
        Как и остальные чтения конфига, любое исключение съедается с откатом на дефолты.
        """
        streak = _DIRECT_OK_FALLBACK_STREAK_DEFAULT
        after = _DIRECT_OK_FALLBACK_AFTER_SEC_DEFAULT
        hold = _DIRECT_OK_FALLBACK_HOLD_SEC_DEFAULT
        try:
            from orch.infra.config import get_config

            cfg = get_config()
            streak = int(getattr(cfg, "direct_ok_fallback_fail_streak", streak))
            after = float(getattr(cfg, "direct_ok_fallback_after_sec", after))
            hold = float(getattr(cfg, "direct_ok_fallback_hold_sec", hold))
        except Exception:
            pass
        # Клампы поверх конфиг-парсера: счётчик 1..1000, срок — [1, сутки].
        streak = max(1, min(streak, 1000))
        after = max(0.0, after)
        hold = max(1.0, min(hold, _DIRECT_OK_FALLBACK_HOLD_SEC_MAX))
        return streak, after, hold

    @staticmethod
    def _fmt_hold_sec(seconds: Any) -> str:
        """Срок паузы по-человечески для маркера лога: ``6 ч`` / ``30 мин`` / ``45 с``."""
        value = float(seconds or 0.0)
        if value >= 3600.0:
            hours = value / 3600.0
            return f"{hours:.0f} ч" if abs(hours - round(hours)) < 0.05 else f"{hours:.1f} ч"
        if value >= 60.0:
            return f"{value / 60.0:.0f} мин"
        return f"{value:.0f} с"

    @staticmethod
    def _probe_ok_reason(result: dict[str, Any]) -> str:
        """Короткая причина «прямая проба жива» для маркера ``[DIRECT]`` (detail + rtt)."""
        detail = str(result.get("detail") or "").strip()
        try:
            rtt = int(result["rtt_ms"]) if result.get("rtt_ms") is not None else None
        except (TypeError, ValueError):
            rtt = None
        text = "прямая проба жива"
        if detail and rtt is not None:
            return f"{text} ({detail}, {rtt} ms)"
        if detail:
            return f"{text} ({detail})"
        if rtt is not None:
            return f"{text} ({rtt} ms)"
        return text

    def _publish_direct_log(self, text: str, kind: str) -> str:
        """Строка решения о прямом проходе: ``[HH:MM:SS] [MARKER] ...`` в SSE с ``kind``.

        Одна строка на смену состояния (не на пакет), маркер в квадратных скобках
        сразу после времени — из него берётся категория (docs/direct-fallback.md).
        Тот же путь, что и остальные log-события, плюс дубль в журнал приложения.
        """
        line = f"[{_now_hhmmss()}] {text}"
        try:
            self._publish_log(line, kind=kind)
        except Exception as exc:  # публикация не имеет права ронять вызывающего
            log(f"direct-маркер не опубликован ({kind}): {exc}", "DEBUG")
        log(line, "INFO")
        return line

    def _expire_direct_fallbacks(self, *, force: bool = False) -> list[str]:
        """Ленивая проверка срока фоллбэков (фонового таймера нет).

        Не чаще ``_DIRECT_OK_FALLBACK_SCAN_SEC`` (вердиктные строки идут потоком):
        спрашиваем core, не истёк ли чей-то ``hold_until``, и на каждую снятую цель
        публикуем одну строку ``[DIRECT] ... фоллбэк истёк`` — смена состояния видна
        в логе, обучение снова получает одну попытку.
        """
        from orch.core import direct as core_direct

        now = time.monotonic()
        with self._direct_ok_lock:
            last = self._direct_ok_fallback_scan_at
            if not force and last is not None and (now - last) < _DIRECT_OK_FALLBACK_SCAN_SEC:
                return []
            self._direct_ok_fallback_scan_at = now
        try:
            expired = core_direct.expire_fallbacks()
        except Exception as exc:
            log(f"direct-fallback: проверка срока не отработала: {exc}", "DEBUG")
            return []
        for target in expired:
            self._publish_direct_log(
                f"[DIRECT] {target} — direct-fallback истёк, снова одна попытка обучения",
                "direct",
            )
        return expired

    def _note_direct_ok_verdict(
        self,
        askey: str,
        host: str,
        ok: bool,
        strategy: int | None = None,
    ) -> None:
        """Хуки direct_ok на вердикте раннера (direct-first + direct-fallback).

        - SUCCESS по ключу (askey, host) сбрасывает счётчики: и гистерезис
          снятия direct_ok, и FAIL-стрик фоллбэка («любой SUCCESS сбрасывает»);
        - FAIL по direct-цели НЕ снимает её сразу: считаем подряд идущие FAIL, на
          ``remove_fails`` ([direct_ok], дефолт 3) — снимаем и снова учимся.
          Это переучивание, НЕ фоллбэк: цель и так уже идёт напрямую (preload
          pass), держать её на прямом проходе и запрещать обучение — терять
          весь смысл продукта;
        - FAIL по цели ВНЕ direct_ok копит стрик «обход хуже ничего»:
          ``fallback_fail_streak`` подряд без единого SUCCESS И непрерывно
          дольше ``fallback_after_sec`` → direct-fallback (пауза обучения на
          ``fallback_hold_sec``, preload pass) + событие с ``mode="fallback"`` +
          одна строка ``[DIRECT-FALLBACK]`` (docs/direct-fallback.md);
        - пока цель в фоллбэке — вердикты её не переучивают;
        - истёкший фоллбэк снимается лениво (``_expire_direct_fallbacks``);
        - любой вердикт по «новому» хосту (нет в locked, не в direct_ok, не в
          whitelist/ignored) → first-sight baseline-проба (в кулдауне — пропуск).
        """
        from orch.core import direct as core_direct

        self._expire_direct_fallbacks()
        mode = core_direct.get_mode(host)
        if ok:
            # Любой SUCCESS по ключу сбрасывает счётчики (даже если host уже не
            # в direct_ok — страховка от «сняли вручную, счётчик остался»).
            with self._direct_ok_lock:
                self._direct_ok_fail_counts.pop((askey, host), None)
                self._fallback_streaks.pop(host, None)
            if mode is not None:
                return
        elif mode == core_direct.MODE_FALLBACK:
            # Обучение приостановлено: цель сидит на прямом проходе, desync её
            # больше не ломает. Счётчики и пробы не трогаем.
            log(
                f"direct_ok: FAIL по {host} [{askey.upper()}] — цель в direct-fallback, "
                f"обучение на паузе",
                "DEBUG",
            )
            return
        elif mode == core_direct.MODE_DIRECT:
            self._note_direct_ok_fail(askey, host, strategy)
            return
        if self._host_in_locked_maps(host) or self._is_skip_park_host(host):
            return
        if not ok and self._note_fallback_streak(askey, host):
            return
        self._maybe_first_direct_probe(askey, host)

    def _note_direct_ok_fail(self, askey: str, host: str, strategy: int | None = None) -> None:
        """Один FAIL по direct-цели: гистерезис до remove_fails → снятие, снова учимся."""
        from orch.core import direct as core_direct

        try:
            remove_fails, readd_cooldown, _ = self._direct_ok_settings()
        except Exception:
            remove_fails, readd_cooldown = _DIRECT_OK_REMOVE_FAILS_DEFAULT, _DIRECT_OK_READD_COOLDOWN_SEC_DEFAULT
        with self._direct_ok_lock:
            count = self._direct_ok_fail_counts.get((askey, host), 0) + 1
            if count < remove_fails:
                self._direct_ok_fail_counts[(askey, host)] = count
                remove_now = False
            else:
                # Порог достигнут: чистим счётчики хоста по всем ключам.
                for key in [k for k in self._direct_ok_fail_counts if k[1] == host]:
                    self._direct_ok_fail_counts.pop(key, None)
                remove_now = True
        if not remove_now:
            log(f"direct_ok: FAIL по {host} [{askey.upper()}] {count}/{remove_fails} — держим", "DEBUG")
            return
        core_direct.remove_direct_ok(host)
        self._publish(
            "direct_ok",
            {
                "target": host,
                "askey": askey,
                "direct_ok": False,
                "mode": core_direct.MODE_DIRECT,
            },
        )
        with self._direct_ok_lock:
            self._direct_ok_readd_after[host] = time.monotonic() + readd_cooldown
        # Ре-адд после снятия идёт снова через first-sight пробу — чистим seen-дедуп,
        # иначе снятый хост больше никогда не вернётся в direct_ok за процесс.
        with self._first_probe_lock:
            self._first_probe_seen.discard(host)
        self._apply_direct_ok_change(host)
        log(
            f"direct_ok: FAIL по {host} [{askey.upper()}] "
            + (f"на strategy {int(strategy)} " if strategy else "")
            + f"— снят из direct_ok ({count} подряд), снова учимся",
            "INFO",
        )

    def _note_fallback_streak(self, askey: str, host: str) -> bool:
        """Один FAIL по цели вне direct_ok: копит стрик «обход хуже ничего».

        Условие фоллбэка — ``fallback_fail_streak`` FAIL подряд без единого SUCCESS
        И непрерывно дольше ``fallback_after_sec`` (любой SUCCESS сбрасывает счётчик
        в ``_note_direct_ok_verdict``). True значит «цель ушла в direct-fallback,
        вердикт обработан»: прямой проход живее сломанного обхода — доступность
        важнее скорости (docs/direct-fallback.md).
        """
        from orch.core import direct as core_direct

        try:
            streak_need, after_sec, hold_sec = self._direct_ok_fallback_settings()
        except Exception:
            streak_need = _DIRECT_OK_FALLBACK_STREAK_DEFAULT
            after_sec = _DIRECT_OK_FALLBACK_AFTER_SEC_DEFAULT
            hold_sec = _DIRECT_OK_FALLBACK_HOLD_SEC_DEFAULT
        now = time.monotonic()
        with self._direct_ok_lock:
            streak = self._fallback_streaks.get(host) or {}
            count = int(streak.get("count") or 0) + 1
            first_at = float(streak.get("first_mono") or now)
            self._fallback_streaks[host] = {
                "count": count,
                "first_mono": first_at,
                "askey": askey,
            }
            if count < streak_need or (now - first_at) < after_sec:
                if count >= streak_need:
                    log(
                        f"direct-fallback: {host} — {count} FAIL подряд, но без успехов "
                        f"всего {now - first_at:.0f} с < {after_sec:.0f} с, держим обучение",
                        "DEBUG",
                    )
                return False
            # Порог достигнут: стрик хоста исчерпан, дальше его не копим.
            self._fallback_streaks.pop(host, None)
        reason = f"{count} FAIL подряд без успехов — обход не помогает"
        core_direct.set_fallback(host, askey, reason, hold_sec)
        fallback = core_direct.get_fallback(host) or {}
        hold_text = self._fmt_hold_sec(float(fallback.get("hold_until") or 0.0) - time.time()
                                       if fallback
                                       else hold_sec)
        self._publish(
            "direct_ok",
            {"target": host, "askey": askey, "direct_ok": True, "mode": core_direct.MODE_FALLBACK},
        )
        self._apply_direct_ok_change(host)
        self._publish_direct_log(
            f"[DIRECT-FALLBACK] {host} — {reason}; обучение приостановлено на {hold_text}",
            "direct_fallback",
        )
        log(
            f"direct-fallback: {host} [{askey.upper()}] — {reason}, пауза обучения на {hold_text}",
            "INFO",
        )
        return True

    def _maybe_first_direct_probe(self, askey: str, host: str) -> None:
        """First-sight baseline-проба нового хоста: асинхронно, reader-тред движка не блокируем.

        Дедуп по seen-множеству в памяти: одна проба на хост за процесс (seen чистится
        при снятии direct_ok — тогда возврат снова через пробу, но не раньше конца
        кулдауна). Если проба ok — target в direct_ok + перегенерация learned lua + bus
        "direct_ok".
        """
        with self._direct_ok_lock:
            cooldown_until = self._direct_ok_readd_after.get(host)
            if cooldown_until is not None:
                if time.monotonic() < cooldown_until:
                    log(
                        f"direct_ok: {host} в кулдауне до "
                        f"{self._fmt_monotonic_as_hhmmss(cooldown_until)}, проба пропущена",
                        "DEBUG",
                    )
                    return
                self._direct_ok_readd_after.pop(host, None)
        with self._first_probe_lock:
            if host in self._first_probe_seen:
                return
            self._first_probe_seen.add(host)
        prober = self._prober
        if prober is None:
            return

        def _job() -> None:
            try:
                result = self._probe_one_sync(prober, host, "baseline")
                if not self._probe_is_baseline_isolated(result):
                    # Пул исчерпан: проба ушла через движок — про прямой доступ она
                    # ничего не говорит, direct_ok по ней не определяем.
                    log(
                        f"direct_ok: проба {host} ушла через движок "
                        f"(port_source={result.get('port_source')}), direct_ok не определяем",
                        "DEBUG",
                    )
                    return
                if result.get("ok"):
                    from orch.core import direct as core_direct

                    core_direct.set_direct_ok(host, askey)
                    self._publish(
                        "direct_ok",
                        {
                            "target": host,
                            "askey": askey,
                            "direct_ok": True,
                            "mode": core_direct.MODE_DIRECT,
                        },
                    )
                    self._apply_direct_ok_change(host)
                    # Одна строка на смену состояния: цель изначально идёт напрямую
                    # (docs/direct-fallback.md, «[DIRECT]»), не путать с фоллбэком.
                    self._publish_direct_log(
                        f"[DIRECT] {host} — {self._probe_ok_reason(result)}, цель на pass",
                        "direct",
                    )
                    log(
                        f"direct_ok: {host} [{askey.upper()}] — baseline ok, direct оставляем (strategy 1 = pass)",
                        "INFO",
                    )
            except Exception as exc:
                log(f"direct_ok: first-sight проба {host} не отработала: {exc}", "DEBUG")

        threading.Thread(target=_job, name=f"orch-first-probe-{host[:40]}", daemon=True).start()

    def _apply_direct_ok_change(self, host: str) -> None:
        """Регенерация learned lua и применение изменения direct_ok к живому движку (debounce).

        Выбранный путь применения (см. orchestra_runner): learned-strategies.lua подаётся
        движку через ``--lua-init`` в runtime-конфиге, а winws2 читает lua-init только при
        старте — HUP (``_reload_running_engine_lists``) перечитывает лишь hostlist-файлы.
        Поэтому здесь: перегенерируем файл через ``runner._generate_learned_lua()`` и, если
        движок запущен, вызываем ``runner.restart()`` (тот же путь, что clear_learned_data /
        import_zapretgui). Debounce: не чаще раза в ``_DIRECT_OK_APPLY_DEBOUNCE_SEC`` на хост —
        изменения копятся в очереди и применяются одним рестартом.

        Коалсинг рестартов ([direct_ok] ``apply_min_interval_sec``): между рестартами,
        инициированными direct_ok-флешем, держим минимум ``apply_min_interval_sec``.
        5-с дебаунс остаётся минимальной задержкой; если с прошлого direct_ok-рестарта
        прошло меньше интервала — таймер переносится на остаток интервала (очередь
        копится, применяется одним рестартом). Рестарты из других путей не трогаем.
        """
        try:
            _, _, apply_min_interval = self._direct_ok_settings()
        except Exception:
            apply_min_interval = _DIRECT_OK_APPLY_MIN_INTERVAL_SEC_DEFAULT
        with self._direct_ok_lock:
            if host not in self._direct_ok_queue:
                self._direct_ok_queue.append(host)
            if self._direct_ok_timer is not None:
                return
            delay = _DIRECT_OK_APPLY_DEBOUNCE_SEC
            if self._direct_ok_last_restart_at is not None:
                elapsed = time.monotonic() - self._direct_ok_last_restart_at
                delay = max(delay, apply_min_interval - elapsed)
            timer = threading.Timer(delay, self._flush_direct_ok_changes)
            timer.daemon = True
            self._direct_ok_timer = timer
            timer.start()

    def _flush_direct_ok_changes(self) -> None:
        """Debounce-воркер: одна регенерация learned lua + один рестарт на всю очередь."""
        with self._direct_ok_lock:
            self._direct_ok_timer = None
            hosts = list(self._direct_ok_queue)
            self._direct_ok_queue.clear()
        if not hosts:
            return
        try:
            runner = self._runner
            if runner is None:
                return
            regenerate = getattr(runner, "_generate_learned_lua", None)
            if callable(regenerate):
                regenerate()
            if runner.is_running():
                with self._op_lock:
                    if runner.is_running():
                        with self._direct_ok_lock:
                            last = self._direct_ok_last_restart_at
                            now = time.monotonic()
                            self._direct_ok_last_restart_at = now
                        elapsed = now - last if last is not None else None
                        tail = (
                            f"прошло {elapsed:.0f} с предыдущего"
                            if elapsed is not None
                            else "первый после старта сервиса"
                        )
                        log(f"direct_ok: рестарт движка (коалсинг: очередь {hosts}, {tail})", "INFO")
                        runner.restart()
        except Exception as exc:
            log(f"direct_ok: применение изменений {hosts} не отработало: {exc}", "ERROR")

    def _on_unlock(self, hostname: str) -> None:
        self._publish("unlock", {"domain": str(hostname)})

    # ==================== фаза/статус ====================

    def _set_phase(self, phase: str) -> None:
        with self._state_lock:
            self._phase = phase

    def status(self) -> dict[str, Any]:
        """GET /api/status — точный формат из docs/api-contract.md."""
        runner = self.ensure_runner()
        running = bool(runner.is_running())
        with self._state_lock:
            # Согласуем phase с фактом: движок мог умереть вне stop().
            if running and self._phase == "stopped":
                self._phase = "running"
            elif not running and self._phase == "running":
                self._phase = "stopped"
            phase = self._phase
        pid = runner.get_pid() if running else None
        payload = {
            "running": running,
            "pid": int(pid) if pid is not None else None,
            "log_id": getattr(runner, "current_log_id", None),
            "phase": phase,
            "last_error": (getattr(runner, "last_start_error", "") or None),
            "last_exit_info": getattr(runner, "last_exit_info", None),
            "workspace": self._workspace_status(),
        }
        # Per-instance статус [engines] (docs/engine-instances.md §Управление):
        # ключ появляется ТОЛЬКО при включённой фиче — формат без неё не меняется.
        # Top-level поля остаются про primary («general») как у одного движка.
        engines = self._ensure_engines()
        if engines is not None:
            payload["engines"] = self._engines_payload(engines)
        return payload

    def _publish_status(self, *, force: bool = False) -> None:
        """Событие SSE `status` при изменении процессного состояния."""
        snapshot = self.status()
        signature = json.dumps(
            {key: value for key, value in snapshot.items() if key != "workspace"},
            sort_keys=True,
            default=str,
            ensure_ascii=False,
        )
        with self._state_lock:
            if not force and signature == self._last_status_signature:
                return
            self._last_status_signature = signature
        self._publish("status", snapshot)

    def _start_monitor(self) -> None:
        """Фоновый следящий тред: ловит смерть движка вне stop()/restart().

        Monitor c _op_lock не конкурирует: пока операция (start/stop/restart)
        владеет _op_lock, фазу двигает сама операция.
        """
        with self._state_lock:
            if self._monitor_started:
                return
            self._monitor_started = True
        threading.Thread(target=self._monitor_loop, name="orch-service-monitor", daemon=True).start()

    def _monitor_loop(self) -> None:
        while True:
            time.sleep(_MONITOR_INTERVAL_SEC)
            if self._op_lock.locked():
                # Идёт управляемая операция жизненного цикла — не мешаем.
                continue
            try:
                self._observe_engine_state()
            except Exception:
                # Monitor не имеет права ронять или шуметь в лог.
                pass
            try:
                self._publish_status()
            except Exception:
                # Monitor не имеет права ронять или шуметь в лог.
                pass
            try:
                # Периодический авто-unpark истёкших парковок (~раз в 60 с).
                self._park_tick_counter += 1
                if self._park_tick_counter >= _PARK_TICK_ITERATIONS:
                    self._park_tick_counter = 0
                    park = self._park_manager
                    if park is not None:
                        park.tick()
            except Exception:
                pass

    # ==================== авто-рестарт движка (unexpected exit) ====================

    def _set_engine_stop_requested(self, value: bool) -> None:
        """Флаг user-инициированной остановки движка (guard _state_lock).

        True ставит engine_stop (и shutdown); False — engine_start/engine_restart
        (пользователь явно хочет работающий движок). Monitor не рестартует движок,
        пока флаг взведён.
        """
        with self._state_lock:
            self._engine_stop_requested = bool(value)

    def _reset_user_engine_intent(self) -> None:
        """Пользователь явно запросил работающий движок: флаг остановки снимаем,
        счётчик авто-рестартов и признак исчерпания попыток сбрасываем."""
        self._set_engine_stop_requested(False)
        with self._state_lock:
            self._auto_restart_attempts = 0
            self._auto_restart_gave_up = False

    @staticmethod
    def _auto_restart_enabled() -> bool:
        """Ключ config.toml auto_restart_engine_on_exit; конфиг недоступен — выключен."""
        try:
            from orch.infra.config import get_config

            return bool(getattr(get_config(), "auto_restart_engine_on_exit", False))
        except Exception:
            return False

    def _observe_engine_state(self) -> None:
        """Monitor-тред: фиксирует переходы running/stopped и неожиданный выход движка.

        Неожиданным считается выход, который произошёл без engine_stop (флаг
        user-остановки снят) при свободном _op_lock. При включённом ключе
        auto_restart_engine_on_exit запускает фоновый рестарт (см. _auto_restart_worker).
        """
        engines = self._engines
        if engines is not None:
            # N экземпляров: у координатора свои per-instance счётчики попыток и
            # флаги пользовательской остановки (docs/engine-instances.md §Управление),
            # поэтому legacy-логика одиночного движка здесь не работает.
            engines.observe()
            return
        runner = self._runner
        if runner is None:
            return
        running = bool(runner.is_running())
        was_running = self._engine_was_running
        now = time.monotonic()
        self._engine_was_running = running
        if running:
            if self._engine_running_since is None:
                self._engine_running_since = now
            return
        lived: float | None = None
        if self._engine_running_since is not None:
            lived = now - self._engine_running_since
            self._engine_running_since = None
        if not was_running:
            return
        with self._state_lock:
            user_requested = self._engine_stop_requested
        if user_requested:
            return
        # Ключ проверяем при каждой смерти: секцию можно переключить без перезапуска app.
        if not self._auto_restart_enabled():
            return
        if lived is not None and lived > _AUTO_RESTART_LIVED_RESET_SEC:
            # Движок прожил достаточно — это не стартовая петля: счётчик сбрасываем.
            with self._state_lock:
                self._auto_restart_attempts = 0
                self._auto_restart_gave_up = False
        with self._state_lock:
            if self._auto_restart_gave_up:
                return
            if self._auto_restart_attempts >= _AUTO_RESTART_MAX_ATTEMPTS:
                self._auto_restart_gave_up = True
                log(
                    f"auto_restart: движок снова вышел после {_AUTO_RESTART_MAX_ATTEMPTS} "
                    "рестартов подряд — авто-рестарт прекращён, нужен ручной запуск",
                    "ERROR",
                )
                return
        threading.Thread(target=self._auto_restart_worker, name="orch-auto-restart", daemon=True).start()

    def _auto_restart_worker(self) -> None:
        """Фоновый авто-рестарт: попытки runner.start() с паузой, счётчик подряд.

        _op_lock уважает, но не ждёт намертво: занят — значит, идёт управляемая
        операция жизненного цикла, она сама двигает фазу. Перед каждой попыткой
        перепроверяет флаг user-остановки и ключ конфига.
        """
        runner = self._runner
        if runner is None:
            return
        while True:
            with self._state_lock:
                if self._engine_stop_requested or self._auto_restart_gave_up:
                    return
                attempts = self._auto_restart_attempts
            if attempts >= _AUTO_RESTART_MAX_ATTEMPTS:
                # Попытки исчерпаны (сюда попадаем после своих же неудачных попыток):
                # лог ошибки и стоп попыток до ручного запуска.
                with self._state_lock:
                    self._auto_restart_gave_up = True
                log(
                    f"auto_restart: {_AUTO_RESTART_MAX_ATTEMPTS} попытки подряд не подняли движок — "
                    "авто-рестарт прекращён, нужен ручной запуск",
                    "ERROR",
                )
                return
            if attempts > 0:
                # Между попытками пауза (первая попытка — сразу после смерти).
                time.sleep(_AUTO_RESTART_PAUSE_SEC)
            with self._state_lock:
                if self._engine_stop_requested or self._auto_restart_gave_up:
                    return
                if self._auto_restart_attempts >= _AUTO_RESTART_MAX_ATTEMPTS:
                    return
            if not self._auto_restart_enabled():
                return
            if not self._op_lock.acquire(blocking=False):
                # Идёт start/stop/restart пользователя — не конкурируем за движок.
                return
            started = False
            try:
                with self._state_lock:
                    if self._engine_stop_requested:
                        # Пользователь успел нажать stop, пока воркер ждал/спал.
                        return
                if runner.is_running():
                    # Кто-то успел поднять движок (пользователь или прошлый воркер).
                    return
                self._set_phase("starting")
                with self._state_lock:
                    self._auto_restart_attempts += 1
                    attempt = self._auto_restart_attempts
                self._ensure_engine_mirror()
                started = bool(runner.start())
                if started:
                    self._set_phase("running")
                    log(
                        f"auto_restart: движок перезапущен после неожиданного выхода "
                        f"(попытка {attempt}/{_AUTO_RESTART_MAX_ATTEMPTS})",
                        "INFO",
                    )
                else:
                    self._set_phase("stopped")
                    message = str(getattr(runner, "last_start_error", "") or "движок не запустился")
                    log(
                        f"auto_restart: попытка {attempt}/{_AUTO_RESTART_MAX_ATTEMPTS} не удалась: {message}",
                        "WARNING",
                    )
            finally:
                self._op_lock.release()
            try:
                self._publish_status(force=True)
            except Exception:
                pass
            if started:
                return

    # ==================== workspace-статус (stale-while-revalidate) ====================

    def _workspace_status(self) -> dict[str, Any]:
        """Зеркало поставки движка: install_root + целостность (contract: workspace).

        Stale-while-revalidate: свежий (TTL) кэш отдаём сразу; протухший — отдаём
        прошлое значение и запускаем verify в фоне (single-flight, не более одного
        одновременного verify) — sha256 зеркала уходит из event loop SSE. Формат
        status() не меняется.
        """
        now = time.monotonic()
        cached = self._workspace_cache
        if cached is not None and (now - cached[0]) < _WORKSPACE_TTL_SEC:
            return cached[1]
        if cached is not None:
            self._schedule_workspace_refresh()
            return cached[1]
        # Первый вызов за процесс: кэша ещё нет — считаем синхронно (иначе в статусе
        # будет пустой workspace) и кладём в кэш.
        result = self._compute_workspace_status()
        self._workspace_cache = (time.monotonic(), result)
        return result

    def _schedule_workspace_refresh(self) -> None:
        """Запускает фоновый verify зеркала; пока идёт предыдущий — не создаёт второй."""
        with self._workspace_refresh_lock:
            if self._workspace_refreshing:
                return
            self._workspace_refreshing = True
        threading.Thread(target=self._workspace_refresh_job, name="orch-workspace-verify", daemon=True).start()

    def _workspace_refresh_job(self) -> None:
        try:
            result = self._compute_workspace_status()
            self._workspace_cache = (time.monotonic(), result)
        except Exception as exc:
            log(f"workspace verify не отработал: {exc}", "DEBUG")
        finally:
            with self._workspace_refresh_lock:
                self._workspace_refreshing = False

    def _compute_workspace_status(self) -> dict[str, Any]:
        """Синхронное вычисление workspace-статуса (дорогое: sha256 всех файлов зеркала)."""
        mirror_ok = True
        mirror_diff: list[str] = []
        try:
            from orch.infra.engine_workspace import get_mirror_status  # контракт infra

            report = get_mirror_status()
            if isinstance(report, tuple):
                ok_raw, diff_raw = report[0], report[1]
            elif isinstance(report, dict):
                ok_raw = report.get("ok", False)
                diff_raw = report.get("diff", [])
            else:
                ok_raw = getattr(report, "ok", False)
                diff_raw = getattr(report, "diff", [])
            mirror_ok = bool(ok_raw)
            mirror_diff = [str(item) for item in (diff_raw or [])]
        except Exception as exc:  # infra ещё не готова — честно отражаем в статусе
            mirror_ok = False
            mirror_diff = [f"mirror status unavailable: {exc}"]
        return {
            "install_root": self._install_root(),
            "mirror_ok": mirror_ok,
            "mirror_diff": mirror_diff,
        }

    def _install_root(self) -> str:
        try:
            from orch.infra.config import get_config  # контракт infra

            return str(getattr(get_config(), "zapret_root", "") or "")
        except Exception:
            runner = self._runner
            return str(getattr(runner, "zapret_path", "") or "") if runner is not None else ""

    def _host_port(self) -> tuple[str, int]:
        try:
            from orch.infra.config import get_config  # контракт infra

            config = get_config()
            return str(getattr(config, "host", "127.0.0.1")), int(getattr(config, "port", 8790))
        except Exception:
            return "127.0.0.1", 8790

    @staticmethod
    def _storage() -> Any:
        """Хранилище (orch.infra.storage) с 39 ключ-функциями формата zapretgui."""
        from orch.infra import storage

        return storage

    # ==================== экземпляры движка ([engines], docs/engine-instances.md) ====================
    # Постоянное деление (решение пользователя): фильтр «general» всегда =
    # «весь трафик минус игровые порты», тумблер есть только у «games» и
    # стартует/гасит его поверх неизменного «general». Персист тумблера в
    # config.toml делает только enable (persist: true, дефолт):
    # start/stop/restart — операции над процессом, они лишь двигают runtime-тумблер.

    def _ensure_engines(self) -> EngineInstances | None:
        """Координатор экземпляров; None — фича выключена (один движок, как раньше).

        Спеки читаются из ``[engines]`` (orch.infra.config: при enabled без явных
        ``[[engines.instances]]`` — дефолт «general» + «games»). Пересечение
        портов — отказ запуска, а не молчаливый «пусть будет»: EngineInstances
        валидирует дизъюнктность в конструкторе, поэтому битый конфиг виден
        сразу и внятной ошибкой.
        """
        if self._engines is not None:
            return self._engines
        try:
            from orch.infra.config import get_config

            specs = specs_from_config(get_config())
        except Exception as exc:
            log(f"[engines] конфиг недоступен ({exc}), работаем одним движком", "WARNING")
            return None
        if not specs:
            return None
        with self._engines_init_lock:
            if self._engines is None:
                names = [spec.name for spec in specs]
                self._engines_primary_name = (
                    GENERAL_INSTANCE_NAME if GENERAL_INSTANCE_NAME in names else names[0]
                )
                try:
                    self._engines = EngineInstances(
                        specs,
                        self._make_instance_runner,
                        auto_restart_enabled_fn=self._auto_restart_enabled,
                    )
                except Exception as exc:
                    log(f"[engines] экземпляры не собраны: {exc}", "ERROR")
                    raise ServiceError(str(exc)) from None
                # Тумблеры стартуют из config.toml: при включённой фиче они равны
                # spec.enabled, а персист из API пишет в файл ровно этот флаг —
                # после перезапуска сервиса состояние памяти и конфига совпадают.
                # Primary в словаре не живёт: собственного тумблера у него нет,
                # он управляется мастером (docs/engine-instances.md).
                self._engine_toggles = {
                    spec.name: bool(spec.enabled)
                    for spec in self._engines.specs
                    if not self._is_primary_spec(spec)
                }
        return self._engines

    def _is_primary_spec(self, spec: Any) -> bool:
        """Экземпляр — primary (legacy-точка совместимости)?"""
        name = str(getattr(spec, "name", "") or "")
        return name == (self._engines_primary_name or GENERAL_INSTANCE_NAME)

    def _make_instance_runner(self, spec: Any) -> Any:
        """Runner одного экземпляра: свой runtime-конфиг, лог-поток и обучение.

        Колбэки обучения (lock/unlock) навешиваются только на primary: парковка,
        direct_ok и DNS-детектор питаются одним потоком решений, иначе два
        экземпляра спорили бы за одни и те же цели. Лог остальных идёт в SSE с
        меткой экземпляра (docs/engine-instances.md §Логи).
        """
        from orch.core.orchestra_runner import OrchestraRunner

        runner = OrchestraRunner(instance=spec)
        if self._is_primary_spec(spec):
            runner.set_output_callback(self._on_output)
            runner.set_lock_callback(self._on_lock)
            runner.set_unlock_callback(self._on_unlock)
        else:
            name = str(getattr(spec, "name", "") or "")
            runner.set_output_callback(
                lambda message, _name=name: self._on_instance_output(_name, message)
            )
        return runner

    def _on_instance_output(self, name: str, message: str) -> None:
        """SSE-лог не-primary экземпляра: строка помечена экземпляром, без обучения.

        Парковка/direct_ok/DNS-детектор сюда не подключаются: у «games» обучение
        выключено (docs/engine-instances.md §Логи), а его вердиктные строки не
        должны менять общие решения «общего» движка.
        """
        line = str(message)
        self._publish_log(f"[{name}] {line}" if name else line)

    def _instance_enabled(self, spec: Any) -> bool:
        """Включён ли экземпляр: primary управляется мастером (всегда «вкл»),
        остальные — тумблером сервиса (он же записан в config.toml) либо спекой.

        Тумблеры инициализируются из ``spec.enabled`` при сборке координатора,
        так что «тумблера ещё не трогали» и «SPEC.enabled» — одно и то же
        значение; fallback нужен только для спеки, которой в словаре
        почему-то нет. У primary собственного тумблера больше нет
        (docs/engine-instances.md «Постоянное деление»): он поднимается
        каждым мастер-стартом, поэтому его эффективный флаг — всегда True.
        """
        if self._is_primary_spec(spec):
            return True
        override = self._engine_toggles.get(str(spec.name))
        return bool(spec.enabled if override is None else override)

    def _engine_instance_payload(self, engines: Any, name: str) -> dict[str, Any]:
        """Статус одного экземпляра: name/enabled/running/pid/log_id/last_error + наборы.

        ``enabled`` считается ровно один раз — здесь, из тумблера: именно он
        выражает пользовательское «участвует в мастер-старте» и именно он
        персистится в config.toml. Флаг спеки — снимок конфига на момент сборки
        координатора, поэтому статус его не переписывает вторым смыслом.
        """
        spec = engines.spec(name)
        return dict(
            engines.instance_status(spec.name, enabled=self._instance_enabled(spec))
        )

    def _engines_payload(self, engines: Any) -> dict[str, Any]:
        """Агрегат по экземплярам для /api/status и /api/engines."""
        return {
            "enabled": True,
            "primary": self._engines_primary_name or GENERAL_INSTANCE_NAME,
            "instances": {
                spec.name: self._engine_instance_payload(engines, spec.name)
                for spec in engines.specs
            },
        }

    @staticmethod
    def _runner_pid(runner: Any) -> int | None:
        """PID живого раннера (None — не running либо опрос не удался)."""
        try:
            pid = runner.get_pid() if runner.is_running() else None
        except Exception:
            pid = None
        return int(pid) if pid is not None else None

    def _sync_phase_with_engines(self, engines: Any) -> None:
        """Фаза сервиса = состояние primary: legacy-агрегат как у одного движка.

        Top-level ``running``/``phase`` в /api/status остаются про «general»
        (через него работают все старые ручки); состояние остальных экземпляров —
        в ключе ``engines``.
        """
        try:
            running = bool(engines.primary.is_running())
        except Exception:
            running = bool(engines.any_running)
        self._set_phase("running" if running else "stopped")

    def _start_enabled_instances(self, engines: Any) -> list[str]:
        """Мастер-старт: primary ВСЕГДА, остальные — по тумблерам; ошибки собираются.

        Порядок — primary первым (дальше по порядку спек): веб не должен
        зависеть от того, поднялся ли игровой инстанс. Ошибка одного
        экземпляра не откатывает уже поднятые.
        """
        errors: list[str] = []
        primary_name = self._engines_primary_name or GENERAL_INSTANCE_NAME
        specs = sorted(
            engines.specs, key=lambda spec: str(spec.name) != primary_name
        )  # stable: primary первым, остальные в порядке спек
        for spec in specs:
            if not self._instance_enabled(spec):
                continue
            runner = engines.get_runner(spec.name)
            try:
                if runner.is_running():
                    continue
            except Exception:
                pass
            try:
                engines.start_instance(spec.name)
            except EngineInstancesError as exc:
                log(f"[engines] {exc}", "ERROR")
                errors.append(str(exc))
        return errors

    def _start_engine_instances_and_report(self, engines: EngineInstances) -> None:
        """Хвост мастер-старта: зеркало, подъём включённых, статус, ошибки.

        Общий шаг ``_engines_start`` и ``_engines_restart`` (был скопирован в
        оба дословно). Ошибка одного экземпляра не откатывает уже поднятые, но
        операция целиком считается неуспешной — как неудачный start одиночного
        движка: сначала честный статус в SSE, потом исключение.
        """
        self._ensure_engine_mirror()
        errors = self._start_enabled_instances(engines)
        self._sync_phase_with_engines(engines)
        self._publish_status(force=True)
        if errors:
            message = "; ".join(errors)
            self._publish("error", {"message": message})
            raise ServiceError(message)

    def _engines_start(self, engines: EngineInstances) -> dict[str, Any]:
        """Мастер-включатель = zapret целиком: primary («general») ВСЕГДА,
        остальные (games) — по тумблеру.

        Фильтр «general» постоянен («весь трафик минус игровые порты»,
        docs/engine-instances.md «Постоянное деление»), поэтому мастер-старт
        не выбирает фильтры — только поднимает процессы. Ошибка одного не
        откатывает уже поднятые (веб не должен падать из-за игрового
        инстанса), но операция целиком считается неуспешной — как
        неудачный start одиночного движка.
        """
        with self._op_lock:
            self._reset_user_engine_intent()
            if not engines.any_running:
                # Ghost-очистка перед spawn: после крэша прошлого сеанса winws2
                # мог остаться жить. Живые экземпляры не трогаем.
                self._ghost_cleanup_engine(engines.primary)
            self._set_phase("starting")
            self._publish_status(force=True)
            self._start_engine_instances_and_report(engines)
        return {
            "ok": True,
            "pid": self._runner_pid(engines.primary),
            "engines": self._engines_payload(engines),
        }

    def _engines_stop(self, engines: EngineInstances) -> dict[str, Any]:
        """Мастер-выключатель: гасит ВСЕ экземпляры, включая выключенные тумблером."""
        with self._op_lock:
            # Пользовательская остановка: авто-рестарт не поднимает движок за спиной.
            self._set_engine_stop_requested(True)
            if not engines.any_running:
                self._set_phase("stopped")
                self._publish_status(force=True)
                return {"ok": True, "engines": self._engines_payload(engines)}
            self._set_phase("stopping")
            self._publish_status(force=True)
            try:
                engines.stop_all()
            except EngineInstancesError as exc:
                message = str(exc)
                self._publish("error", {"message": message})
                self._sync_phase_with_engines(engines)
                self._publish_status(force=True)
                raise ServiceError(message) from None
            self._sync_phase_with_engines(engines)
            self._publish_status(force=True)
        return {"ok": True, "engines": self._engines_payload(engines)}

    def _engines_restart(self, engines: EngineInstances) -> dict[str, Any]:
        """Мастер-рестарт ([engines]): stop_all + start всех включённых."""
        with self._op_lock:
            self._reset_user_engine_intent()
            self._set_phase("stopping")
            self._publish_status(force=True)
            try:
                engines.stop_all()
            except EngineInstancesError as exc:
                message = f"Не удалось остановить экземпляры движка: {exc}"
                self._sync_phase_with_engines(engines)
                self._publish("error", {"message": message})
                self._publish_status(force=True)
                raise ServiceError(message) from None
            self._set_phase("starting")
            self._publish_status(force=True)
            self._start_engine_instances_and_report(engines)
        return {
            "ok": True,
            "pid": self._runner_pid(engines.primary),
            "engines": self._engines_payload(engines),
        }

    def _engine_runners(self, runner: Any = None) -> list[Any]:
        """Все раннеры движка: N экземпляров при [engines], иначе один.

        ``runner`` — legacy-путь (обычно self._runner / ensure_runner()): при
        выключенной фиче множество ровно из него одного, поэтому циклы по списку
        ведут себя как прежде.
        """
        engines = self._engines
        if engines is not None:
            return [engines.get_runner(spec.name) for spec in engines.specs]
        return [runner] if runner is not None else []

    def _engine_any_running(self, runner: Any = None) -> bool:
        """Жив ли хоть один экземпляр движка (при выключенной фиче — один runner)."""
        for item in self._engine_runners(runner):
            try:
                if item.is_running():
                    return True
            except Exception:
                continue
        return False

    def _shutdown_stop_engine(self, runner: Any = None) -> bool:
        """Стоп движка на выходе: все экземпляры при [engines], иначе один runner.

        Ошибка не пробрасывается: shutdown не должен падать, осиротевшие процессы
        добирает ghost-очистка по exe-пути следом.
        """
        engines = self._engines
        if engines is not None:
            try:
                engines.stop_all()
                return True
            except Exception as exc:
                log(f"service.shutdown: стоп экземпляров не отработал: {exc}", "WARNING")
                return False
        return bool(runner.stop()) if runner is not None else False

    def _pass_first_payload(self, enabled: bool) -> dict[str, Any]:
        # The saved flag is deliberately separate from the mode loaded on start.
        # Inspect existing runners only: neither GET nor PUT should create one.
        active: dict[str, bool | None] = {}
        unsupported: list[str] = []
        engines = self._engines
        if engines is None:
            names = ["single"] if self._runner is not None else []
        else:
            names = [spec.name for spec in engines.specs]
        incomplete = False
        for name in names:
            try:
                runner = engines.get_runner(name) if engines is not None else self._runner
                running = runner.is_running() if runner is not None else None
            except Exception:
                running = None
            if type(running) is not bool:
                incomplete = True
                continue
            if not running:
                continue
            try:
                if getattr(runner, "pass_first_supported", None) is False:
                    unsupported.append(name)
                    active[name] = None
                    continue
                flag = getattr(runner, "pass_first_enabled", None)
            except Exception:
                flag = None
            active[name] = flag if type(flag) is bool else None

        modes = {flag for name, flag in active.items() if name not in unsupported}
        if incomplete or None in modes:
            runtime = "unknown"
        elif not modes:
            runtime = "unsupported" if unsupported else "stopped"
        elif len(modes) > 1:
            runtime = "mixed"
        else:
            runtime = "on" if True in modes else "off"
        return {
            "ok": True,
            "enabled": enabled,
            "restart_required": any(value is not enabled for value in modes),
            "runtime": runtime,
            "active_instances": active,
            "unsupported_instances": unsupported,
        }

    def pass_first_status(self) -> dict[str, Any]:
        """Saved setting, not an assertion that all running engines use it."""
        from orch.infra.config import config_path
        from orch.infra.config_toml_edit import ConfigEditError, read_pass_first_enabled

        try:
            with self._op_lock:
                return self._pass_first_payload(read_pass_first_enabled(config_path()))
        except ConfigEditError as exc:
            raise ServiceError(str(exc)) from None

    def pass_first_save(self, payload: Any) -> dict[str, Any]:
        """Save for the next start. Do not restart, change locks or schedule probes."""
        from orch.infra.config import config_path, reload_config
        from orch.infra.config_toml_edit import ConfigEditError, persist_pass_first_enabled

        if not isinstance(payload, dict) or set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
            raise ValueError("Pass First: требуется только enabled (true или false)")
        enabled = payload["enabled"]
        try:
            with self._op_lock, self._config_write_lock:
                persist_pass_first_enabled(config_path(), enabled)
                if reload_config().pass_first_enabled is not enabled:
                    raise ServiceError("Не удалось подтвердить [pass_first].enabled после сохранения")
                return self._pass_first_payload(enabled)
        except ConfigEditError as exc:
            raise ServiceError(str(exc)) from None

    def engines_status(self) -> dict[str, Any]:
        """GET /api/engines → {enabled, primary, instances: {name: {...}}}.

        Выключенная фича отдаёт ``{enabled: false, primary: null, instances: {}}``
        и не создаёт ни одного раннера: поведение одного движка не меняется.
        """
        engines = self._ensure_engines()
        if engines is None:
            return {"enabled": False, "primary": None, "instances": {}}
        return self._engines_payload(engines)

    def _require_engines(self) -> EngineInstances:
        """Координатор для per-instance операций; выключенная фича — ValueError (400)."""
        engines = self._ensure_engines()
        if engines is None:
            raise ValueError(
                "экземпляры движка выключены ([engines].enabled = false в config.toml): "
                "работает один движок, per-instance операции недоступны"
            )
        return engines

    def _reject_master_managed_instance(self, spec: Any) -> None:
        """Primary («general») управляется мастером: per-instance ручек у него нет.

        docs/engine-instances.md «Постоянное деление»: «general» — это и есть
        мастер «Запуск/Остановка» (поднимается каждым мастер-стартом, его
        фильтр постоянен). Пер-instance стоп/старт/рестарт/тумблер на нём
        породили бы состояние «zapret выключен, а игры работают» — отказываем
        с внятным текстом (API отдаёт это как 400).
        """
        if self._is_primary_spec(spec):
            name = str(getattr(spec, "name", "") or GENERAL_INSTANCE_NAME)
            raise ValueError(
                f"экземпляр «{name}» управляется кнопкой «Запуск/Остановка» (мастером): "
                "собственных тумблера и старт/стопа у него нет — используйте "
                "мастер-ручки POST /api/engine/start|stop|restart"
            )

    def engine_instance_start(self, name: str) -> dict[str, Any]:
        """POST /api/engines/{name}/start — старт одного экземпляра (тумблер «вкл»).

        Работает и для выключенного в конфиге экземпляра: явный старт — это
        пользовательское «хочу, чтобы работал», поэтому тумблер ставится во «вкл».
        Для primary («general») — ValueError: он управляется мастером.
        """
        engines = self._require_engines()
        spec = engines.spec(name)
        self._reject_master_managed_instance(spec)
        with self._op_lock:
            self._engine_toggles[spec.name] = True
            try:
                # Свежий data-root без data/engine: тумблер обязан сам
                # восстановить зеркало, а не падать «не готов к запуску»
                # (ensure идемпотентен по манифесту .mirror.json).
                self._ensure_engine_mirror()
                engines.start_instance(spec.name)
            except EngineInstancesError as exc:
                self._publish("error", {"message": str(exc)})
                raise ServiceError(str(exc)) from None
            self._sync_phase_with_engines(engines)
            self._publish_status(force=True)
        return {"ok": True, "engine": self._engine_instance_payload(engines, spec.name)}

    def engine_instance_stop(self, name: str) -> dict[str, Any]:
        """POST /api/engines/{name}/stop — стоп одного; второй продолжает работать."""
        engines = self._require_engines()
        spec = engines.spec(name)
        self._reject_master_managed_instance(spec)
        with self._op_lock:
            self._engine_toggles[spec.name] = False
            try:
                engines.stop_instance(spec.name)
            except EngineInstancesError as exc:
                self._publish("error", {"message": str(exc)})
                raise ServiceError(str(exc)) from None
            self._sync_phase_with_engines(engines)
            self._publish_status(force=True)
        return {"ok": True, "engine": self._engine_instance_payload(engines, spec.name)}

    def engine_instance_restart(self, name: str) -> dict[str, Any]:
        """POST /api/engines/{name}/restart — рестарт ТОЛЬКО своего экземпляра.

        Правка игрового профиля не рвёт веб и наоборот (docs/engine-instances.md
        §Управление): второй экземпляр не трогается вообще. Для primary — ValueError.
        """
        engines = self._require_engines()
        spec = engines.spec(name)
        self._reject_master_managed_instance(spec)
        with self._op_lock:
            self._engine_toggles[spec.name] = True
            try:
                # Рестарт — тоже старт: зеркало ensured (см. engine_instance_start).
                self._ensure_engine_mirror()
                engines.restart_instance(spec.name)
            except EngineInstancesError as exc:
                self._publish("error", {"message": str(exc)})
                raise ServiceError(str(exc)) from None
            self._sync_phase_with_engines(engines)
            self._publish_status(force=True)
        return {"ok": True, "engine": self._engine_instance_payload(engines, spec.name)}

    def engine_instance_set_enabled(
        self, name: str, enabled: bool, *, persist: bool = True
    ) -> dict[str, Any]:
        """POST /api/engines/{name}/enable {enabled, persist} — тумблер экземпляра.

        Единственный per-instance переключатель — «игры» (docs/engine-instances.md
        «Постоянное деление»): выключение = стоп games (общий продолжает
        работать, игровой трафик идёт напрямую, мимо WinDivert), включение =
        старт games поверх неизменного «general». Тумблер «general» не
        существует: enable/start/stop/restart на primary — ValueError (400).

        Тумблер персистится в config.toml (``persist: false``
        — прежнее поведение, только память сервиса): правится ровно значение
        ``enabled`` у этого ``[[engines.instances]]``, комментарии, CRLF и
        прочие ключи файла остаются как были (``infra.config_toml_edit``,
        атомарная запись temp + replace).

        Запись идёт ДО операции и под ``_op_lock`` (как start/stop/restart):
        если файл записать не удалось, состояние сервиса не меняется вовсе —
        тумблер не переключается «наполовину» и не расходится с конфигом.
        Ошибка самой операции тумблер не откатывает: статус честно покажет
        enabled=false + running=true (или наоборот).
        """
        engines = self._require_engines()
        spec = engines.spec(name)
        self._reject_master_managed_instance(spec)
        flag = bool(enabled)
        with self._op_lock:
            persisted = False
            if persist:
                self._persist_instance_enabled(engines, spec, flag)
                persisted = True
            self._engine_toggles[spec.name] = flag
            try:
                if flag:
                    # Тумблер «вкл» = старт экземпляра: на свежем data-root
                    # без data/engine зеркало ensured здесь, а не только у
                    # мастер-старта (engine_start / _engines_start).
                    self._ensure_engine_mirror()
                    engines.start_instance(spec.name)
                else:
                    engines.stop_instance(spec.name)
            except EngineInstancesError as exc:
                self._publish("error", {"message": str(exc)})
                raise ServiceError(str(exc)) from None
            self._sync_phase_with_engines(engines)
            self._publish_status(force=True)
            payload = self._engine_instance_payload(engines, spec.name)
        return {"ok": True, "engine": payload, "persisted": persisted}

    def _persist_instance_enabled(self, engines: Any, spec: Any, enabled: bool) -> None:
        """Пишет ``enabled`` экземпляра в config.toml и перечитывает конфиг.

        Хирургическая правка: у нужного ``[[engines.instances]]`` меняется
        только значение ``enabled``; недостающие блоки дописываются целиком из
        рантайм-спек (иначе после перезапуска экземпляр взял бы дефолты и
        потерял свои наборы портов). Существующие блоки остальных экземпляров
        не правятся и не валидируются: у primary («general») поле ``enabled``
        игнорируется (docs/engine-instances.md «Постоянное деление»), и
        легаси-``false`` в его блоке не должно ронять персист тумблера «games».
        """
        from orch.infra.config import config_path
        from orch.infra.config_toml_edit import ConfigEditError, persist_instance_enabled

        instances = [
            {
                "name": item.name,
                "enabled": bool(enabled)
                if item.name == spec.name
                else self._instance_enabled(item),
                "tcp_ports": list(item.tcp_ports),
                "udp_ports": list(item.udp_ports),
                "capture_inbound": bool(item.capture_inbound),
                "raw_parts": list(item.raw_parts),
                "learning_enabled": bool(item.learning_enabled),
            }
            for item in engines.specs
        ]
        try:
            with self._config_write_lock:
                persist_instance_enabled(config_path(), spec.name, bool(enabled), instances)
        except ConfigEditError as exc:
            raise ServiceError(f"Тумблер не сохранён в config.toml: {exc}") from None
        self._reload_config_quietly()

    @staticmethod
    def _reload_config_quietly() -> None:
        """``reload_config()`` без падения наружу: тумблер уже в памяти.

        Перечитывание нужно, чтобы ``get_config()`` отдавал персистнутый флаг
        (на нём строится следующий старт сервиса). Ошибка только логируется:
        файл к этому моменту записан и проверен, статус экземпляра честный.
        """
        try:
            from orch.infra.config import reload_config

            reload_config()
        except Exception as exc:
            log(f"[engines] config.toml после персиста не перечитан: {exc}", "WARNING")

    # ==================== движок: start/stop/restart ====================

    @staticmethod
    def _ghost_cleanup_engine(runner: Any = None) -> None:
        """Завершает осиротевшие процессы нашего winws2 (TERM→grace→Terminate).

        Пути — те же, по которым runner ищет/спавнит движок (runner.winws_exe в
        workspace; без runner'а — из layout); winws из другой установки не трогается
        (проверка exe-пути внутри). Ошибки глотаются с логом: очистка — вспомогательный
        шаг перед spawn/выходом.
        """
        try:
            from orch.infra.winws_engine import stop_engine_processes

            exe = str(getattr(runner, "winws_exe", "") or "")
            if not exe:
                from orch.infra.layout import APPLICATION_PATHS, EXE_NAME_WINWS2

                exe = str(APPLICATION_PATHS.exe_dir / EXE_NAME_WINWS2)
            if not exe:
                return
            result = stop_engine_processes((exe,))
            if result.stopped or result.failed or result.foreign or result.snapshot_failed:
                log(
                    "ghost-очистка winws2: "
                    f"stopped={list(result.stopped)} failed={list(result.failed)} "
                    f"foreign={[record.pid for record in result.foreign]} "
                    f"snapshot_failed={result.snapshot_failed}",
                    "INFO" if result.ok else "WARNING",
                )
            else:
                log("ghost-очистка winws2: осиротевших процессов нет", "DEBUG")
        except Exception as exc:
            log(f"ghost-очистка winws2 не отработала: {exc}", "WARNING")

    def _ensure_engine_mirror(self) -> None:
        """Самовосстановление зеркала data/engine перед стартом движка.

        ensure_mirror идемпотентен (манифест .mirror.json: совпадающие файлы
        пропускаются), поэтому безопасно звать перед каждым стартом — чинит
        свежую машину или переезд data/ без ручного синка.
        """
        try:
            from orch.infra.engine_workspace import ensure_mirror  # контракт infra
            from orch.infra.layout import APPLICATION_PATHS

            ensure_mirror(APPLICATION_PATHS)
        except FileNotFoundError as exc:
            # Установки нет — prepare() ниже отработает это с понятной ошибкой.
            log(f"engine_start: зеркало не синкнуто (нет установки): {exc}", "WARNING")
        except Exception as exc:
            log(f"engine_start: синк зеркала не удался: {exc}", "WARNING")

    def engine_start(self) -> dict[str, Any]:
        """POST /api/engine/start → {ok, pid}. Старт до READY_MARKER (блокирующе).

        При ``[engines].enabled`` ручка становится мастер-включателем = zapret
        целиком: поднимает «general» всегда, остальные экземпляры — по
        тумблерам (docs/engine-instances.md §Управление).
        """
        engines = self._ensure_engines()
        if engines is not None:
            return self._engines_start(engines)
        with self._op_lock:
            runner = self.ensure_runner()
            # Пользователь хочет движок: снимаем флаг остановки, сбрасываем счётчик
            # авто-рестартов.
            self._reset_user_engine_intent()
            # Ghost-очистка перед spawn: после крэша прошлого сеанса winws2 мог остаться
            # жить — иначе runner.start() упадёт на "A copy of winws2 is already running".
            # Свой живой движок не трогаем (is_running → ничего очищать не нужно).
            if not runner.is_running():
                self._ghost_cleanup_engine(runner)
            if runner.is_running():
                # Уже работает (в т.ч. выиграл гонку у фонового авто-рестарта):
                # идемпотентный успех вместо ошибки runner.start() "уже запущен".
                self._set_phase("running")
                self._publish_status(force=True)
                pid = runner.get_pid()
                return {"ok": True, "pid": int(pid) if pid is not None else None}
            self._set_phase("starting")
            self._publish_status(force=True)
            self._ensure_engine_mirror()
            started = bool(runner.start())
            if not started:
                self._set_phase("stopped")
                message = str(getattr(runner, "last_start_error", "") or "Не удалось запустить движок")
                self._publish("error", {"message": message})
                self._publish_status(force=True)
                raise ServiceError(message)
            self._set_phase("running")
            self._publish_status(force=True)
            pid = runner.get_pid()
        return {"ok": True, "pid": int(pid) if pid is not None else None}

    def engine_stop(self) -> dict[str, Any]:
        """POST /api/engine/stop → {ok}. Идемпотентен: незапущенный — уже остановлен.

        При ``[engines].enabled`` — мастер-выключатель: гасит все экземпляры.
        """
        engines = self._ensure_engines()
        if engines is not None:
            return self._engines_stop(engines)
        with self._op_lock:
            runner = self.ensure_runner()
            # Пользовательская остановка: авто-рестарт после неожиданного выхода
            # не должен поднимать движок за спиной у пользователя.
            self._set_engine_stop_requested(True)
            if not runner.is_running():
                self._set_phase("stopped")
                self._publish_status(force=True)
                return {"ok": True}
            self._set_phase("stopping")
            self._publish_status(force=True)
            stopped = bool(runner.stop())
            self._set_phase("stopped")
            if not stopped:
                # Честный инвариант stop (recon-01): без подтверждённой смерти
                # процесса успех не отдаём.
                message = f"winws2 не завершился за таймаут (PID: {runner.get_pid()})"
                self._publish("error", {"message": message})
                self._publish_status(force=True)
                raise ServiceError(message)
            self._publish_status(force=True)
        return {"ok": True}

    def engine_restart(self) -> dict[str, Any]:
        """POST /api/engine/restart → {ok}. Полный stop + start.

        При ``[engines].enabled`` — мастер-рестарт всех включённых экземпляров.
        """
        engines = self._ensure_engines()
        if engines is not None:
            return self._engines_restart(engines)
        with self._op_lock:
            runner = self.ensure_runner()
            # Пользователь хочет работающий движок: как в engine_start (флаг/счётчик).
            self._reset_user_engine_intent()
            if runner.is_running():
                self._set_phase("stopping")
                self._publish_status(force=True)
                if not runner.stop():
                    self._set_phase("stopped")
                    message = f"Не удалось остановить движок для перезапуска (PID: {runner.get_pid()})"
                    self._publish("error", {"message": message})
                    self._publish_status(force=True)
                    raise ServiceError(message)
            self._set_phase("starting")
            self._publish_status(force=True)
            self._ensure_engine_mirror()
            if not runner.start():
                self._set_phase("stopped")
                message = str(getattr(runner, "last_start_error", "") or "Не удалось запустить движок после остановки")
                self._publish("error", {"message": message})
                self._publish_status(force=True)
                raise ServiceError(message)
            self._set_phase("running")
            self._publish_status(force=True)
            pid = runner.get_pid()
        return {"ok": True, "pid": int(pid) if pid is not None else None}

    # ==================== сброс обучения / импорт ====================

    @staticmethod
    def _rank_learning_cycle(primary: Any, samples: dict, previous: dict, rtt=None) -> dict | None:
        """A missing layout or no matching fingerprints must leave the order untouched."""
        from orch.core.learning_order import layout_for_runner, rank_order

        try:
            layout = layout_for_runner(primary)
        except FileNotFoundError:
            return None
        counts = {}
        for key, ids in layout.items():
            for strategy, digest in ids.items():
                pair = samples.get(digest)
                if (
                    isinstance(pair, list) and len(pair) == 2
                    and all(type(n) is int and n >= 0 for n in pair) and sum(pair)
                ):
                    counts.setdefault(key, {})[strategy] = pair
        return rank_order(layout, counts, previous, rtt=rtt) if counts else None

    def learned_reset(self, order: str = "keep") -> dict[str, Any]:
        """Stop learning writers, commit one reset, restore only previously active writers."""
        from orch.core.locked_strategies_manager import LockedStrategiesManager

        if order not in ("keep", "recalculate"):
            raise ValueError("Неизвестный режим сброса обучения")
        with self._op_lock:
            primary = self.ensure_runner()
            engines = self._engines
            writers = [
                (runner, name)
                for runner, name, _ in self._log_runners(primary)
                if getattr(runner, "learning_enabled", True)
            ]
            active = [(r, name) for r, name in writers if r.is_running()]
            committed = recalculated = False
            errors = []
            try:
                if active:
                    self._set_phase("stopping")
                    self._publish_status(force=True)
                for runner, name in active:
                    if engines is not None:
                        engines.stop_instance(name)
                    elif not runner.stop():
                        raise ServiceError("Движок не подтвердил остановку")
                for runner, name in writers:
                    # stop() has a bounded join and can itself enqueue a final save().
                    reader = getattr(runner, "output_thread", None)
                    if reader is not None and reader.is_alive():
                        reader.join(timeout=3.0)
                    if runner.is_running() or (reader is not None and reader.is_alive()):
                        raise ServiceError(f"{name or 'Движок'}: сбор результатов ещё не завершён")
                    live_rtt = getattr(runner, "_live_rtt", None)
                    if live_rtt is not None and not live_rtt.close():
                        raise ServiceError("Не удалось сохранить статистику RTT завершённого цикла")
                    recorder = getattr(runner, "_learning_order_stats", None)
                    if recorder is not None and not recorder.flush():
                        raise ServiceError("Не удалось сохранить статистику завершённого цикла")
                    runner.locked_manager.flush()
                    runner.locked_manager.flush_history()

                def rank(samples, before):
                    # The callback runs under reset's lock and BEGIN IMMEDIATE.
                    rtt = self._storage().get_learning_rtt()
                    return self._rank_learning_cycle(primary, samples, before, rtt)

                recalculated = LockedStrategiesManager.reset_learning(
                    [runner.locked_manager for runner, _ in writers],
                    rank if order == "recalculate" else None,
                )
                committed = True
                # start() rebuilds this generated file from the newly committed state.
                for runner, _ in writers:
                    getattr(runner, "_success_counts", {}).clear()
                    if getattr(runner, "user_lua_path", None):
                        (Path(runner.user_lua_path) / "learned-strategies.lua").unlink(missing_ok=True)
            except Exception as exc:
                errors.append(str(exc))

            for runner, name in active:
                try:
                    if runner.is_running():
                        continue
                    reader = getattr(runner, "output_thread", None)
                    if reader is not None and reader.is_alive():
                        raise ServiceError("предыдущий сбор результатов не завершён")
                    if engines is not None:
                        engines.start_instance(name)
                    elif not runner.start():
                        raise ServiceError(getattr(runner, "last_start_error", "") or "запуск не подтверждён")
                    if not runner.is_running():
                        raise ServiceError("процесс завершился при запуске")
                except Exception as exc:
                    errors.append(f"Не удалось перезапустить {name or 'движок'}: {exc}")
            self._set_phase("running" if primary.is_running() else "stopped")
            self._publish_status(force=True)
            if errors:
                message = ("Обучение сброшено, но " if committed else "Обучение не сброшено: ") + "; ".join(errors)
                self._publish("error", {"message": message})
                raise ServiceError(message)
            result = {"ok": True, "restarted": bool(active)}
            if order == "recalculate":
                result["order_recalculated"] = recalculated
            return result

    def import_zapretgui(self) -> dict[str, Any]:
        """POST /api/import/zapretgui → разовый импорт обучения установки (read-only)."""
        from orch.infra.storage import import_from_zapretgui  # контракт infra (сигнатура донора)

        with self._op_lock:
            counts = dict(import_from_zapretgui() or {})
            runner = self.ensure_runner()
            restarted = False
            if runner.is_running():
                # Импорт менял стор: живой runner перечитает его при рестарте
                # (start() зовёт load_existing_strategies()).
                if not runner.restart():
                    raise ServiceError("Импорт прошёл, но перезапустить движок не удалось")
                restarted = True
                self._set_phase("running")
            else:
                self._reload_managers(runner)
            self._publish_status(force=True)
        return {"ok": True, "imported": counts, "restarted": restarted}

    @staticmethod
    def _reload_managers(runner: Any) -> None:
        """Перечитывает менеджеры runner'а из стора (движок остановлен)."""
        try:
            runner.blocked_manager.load()
            runner.locked_manager.load()
        except Exception:
            pass

    # ==================== логи ====================

    def logs_list(self) -> list[dict[str, Any]]:
        """GET /api/logs → [{log_id, size, created, instance}].

        При ``[engines]`` список собирается по ВСЕМ экземплярам: у каждого свой
        поток ``orchestra_<name>_*.log``, и без этого логи игрового экземпляра
        на страницу «Логи» не попадали вообще.

        Форма ``log_id``:

        - primary — как раньше (``20250101_120000``): его id ходит и в
          ``/api/status``, и в старых ссылках, ломать нечего;
        - остальные — ``orchestra_<name>_<id>``: имя экземпляра видно из id
          (``instance_of_log_id()`` в UI разбирает ровно эти формы), и по нему
          же ``log_read``/``log_delete`` находят нужный раннер.

        Поле ``instance`` есть в каждом элементе всегда: UI берёт его в
        приоритете перед разбором id (``_instance_of_row``), а незнакомые имена
        экземпляров (не general/games) парсер id иначе не узнал бы. Пустая
        строка = фича выключена, единственный движок без метки.
        """
        primary = self.ensure_runner()
        entries: list[dict[str, Any]] = []
        for runner, name, is_primary in self._log_runners(primary):
            for entry in runner.get_log_history() or []:
                log_id = str(entry.get("id", ""))
                entries.append(
                    {
                        "log_id": log_id
                        if is_primary
                        else f"{_LOG_ID_INSTANCE_PREFIX}{name}_{log_id}",
                        "size": int(entry.get("size", 0)),
                        "created": entry.get("created", ""),
                        "instance": name,
                    }
                )
        return entries

    def _log_runners(self, primary: Any = None) -> list[tuple[Any, str, bool]]:
        """Раннеры для операций с логами: [(раннер, имя экземпляра, это_primary)].

        Без фичи — один раннер без имени (id логов прежние, ``instance`` пустой).
        С фичей — все экземпляры в порядке спек (primary раньше остальных).
        ``ensure_runner()`` зовётся первым: он и собирает координатор лениво.
        """
        runner = primary if primary is not None else self.ensure_runner()
        engines = self._engines
        if engines is None:
            return [(runner, "", True)]
        primary_name = self._engines_primary_name or GENERAL_INSTANCE_NAME
        return [
            (engines.get_runner(spec.name), spec.name, spec.name == primary_name)
            for spec in engines.specs
        ]

    def _resolve_log_target(self, log_id: str) -> tuple[Any, str]:
        """log_id → (раннер экземпляра, id без префикса ``orchestra_<name>_``).

        Приоритет — самое длинное имя: «games_2_…» не должен достаться «games».
        id без известного префикса — лог primary (в UI так же: неизвестное имя
        = лог «общего» экземпляра).
        """
        text = str(log_id or "").strip()
        engines = self._engines
        if engines is not None:
            targets = sorted(self._log_runners(), key=lambda item: len(item[1]), reverse=True)
            for runner, name, _is_primary in targets:
                if not name:
                    continue
                prefix = f"{_LOG_ID_INSTANCE_PREFIX}{name}_"
                if text.startswith(prefix) and len(text) > len(prefix):
                    return runner, text[len(prefix) :]
        return self.ensure_runner(), text

    def log_read(self, log_id: str, max_bytes: int = 1_048_576) -> dict[str, Any]:
        """GET /api/logs/{log_id}?max_bytes=... → {log_id, tail}."""
        log_id = str(log_id or "").strip()
        if not log_id:
            raise ServiceError("Не указан идентификатор лога")
        try:
            limit = int(max_bytes)
        except (TypeError, ValueError):
            limit = 1_048_576
        limit = max(1, min(limit, _MAX_LOG_TAIL_BYTES))
        runner, runner_log_id = self._resolve_log_target(log_id)
        content = runner.get_log_content(runner_log_id, limit)
        if content is None:
            raise ServiceError(f"Лог не найден: {_LOG_ID_INSTANCE_PREFIX}{runner_log_id}.log")
        return {"log_id": log_id, "tail": content}

    def log_delete(self, log_id: str) -> dict[str, Any]:
        """DELETE /api/logs/{log_id} — удаляет лог того экземпляра, чей это id."""
        log_id = str(log_id or "").strip()
        if not log_id:
            raise ServiceError("Не указан идентификатор лога")
        runner, runner_log_id = self._resolve_log_target(log_id)
        deleted = bool(runner.delete_log(runner_log_id))
        return {"ok": True, "deleted": deleted}

    def logs_clear(self) -> dict[str, Any]:
        """POST /api/logs/clear — чистит историю ВСЕХ экземпляров.

        Активный лог движка не трогаем (как в доноре). При выключенной фиче
        множество ровно из одного раннера — прежнее поведение.
        """
        deleted = 0
        for runner, _name, _is_primary in self._log_runners():
            deleted += int(runner.clear_all_logs() or 0)
        return {"ok": True, "deleted": deleted}

    # ==================== locked ====================

    def locked_list(self, *, filter_text: str = "", askey: str = "") -> dict[str, Any]:
        """GET /api/locked?filter=&askey= → {askeys, items, counts}."""
        from orch.domain.managed_lists_workflow import reload_locked_snapshot

        runner = self.ensure_runner()
        askey_all = self.ASKEY_ALL
        snapshot = reload_locked_snapshot(orchestra=self, runner=runner, askey_all=askey_all)
        self._remember_direct_locked(snapshot)
        # Для пер-item флагов нужны свежие менеджеры: snapshot.reload уже
        # перезагрузил locked; blocked нужен отдельно.
        locked_manager = runner.locked_manager
        blocked_manager = runner.blocked_manager
        blocked_manager.load()

        # counts считаем по полному срезу (сводка датасета), items — после фильтра.
        counts: dict[str, int] = {key: 0 for key in askey_all}
        for item in snapshot.items:
            counts[item.askey] = counts.get(item.askey, 0) + 1
        counts["total"] = len(snapshot.items)

        needle = str(filter_text or "").strip().lower()
        askey_filter = str(askey or "").strip().lower()
        items: list[dict[str, Any]] = []
        for item in snapshot.items:
            if needle and needle not in item.domain.lower():
                continue
            if askey_filter and item.askey != askey_filter:
                continue
            items.append(
                {
                    "domain": item.domain,
                    "strategy": int(item.strategy),
                    "user_locked": bool(locked_manager.is_user_locked(item.domain, item.askey)),
                    "is_blocked": bool(blocked_manager.is_blocked(item.domain, int(item.strategy), item.askey)),
                    "askey": item.askey,
                }
            )
        items.sort(key=lambda entry: (entry["domain"].lower(), entry["askey"], entry["strategy"]))
        return {
            "askeys": list(askey_all),
            "items": items,
            "counts": counts,
            "shown": len(items),
        }

    def user_lock(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/locked {domain, askey, strategy} — user-lock (+рестарт если шёл)."""
        payload = payload or {}
        domain = _norm_domain(payload.get("domain"))
        askey = self._norm_askey(payload.get("askey"))
        strategy = _norm_strategy(payload.get("strategy"))
        from orch.domain.managed_lists_workflow import add_locked_strategy

        with self._op_lock:
            result = add_locked_strategy(
                orchestra=self,
                runner=self.ensure_runner(),
                direct_locked_by_askey=self._direct_locked_by_askey,
                domain=domain,
                strategy=strategy,
                askey=askey,
            )
            self._publish_status(force=True)
        return {"ok": True, "changed": bool(result.changed), "restarted": bool(result.restarted)}

    def user_unlock(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """DELETE /api/locked {domain, askey} — user-unlock (+рестарт если шёл)."""
        payload = payload or {}
        domain = _norm_domain(payload.get("domain"))
        askey = self._norm_askey(payload.get("askey"))
        from orch.domain.managed_lists_workflow import remove_locked_strategy

        with self._op_lock:
            result = remove_locked_strategy(
                orchestra=self,
                runner=self.ensure_runner(),
                direct_locked_by_askey=self._direct_locked_by_askey,
                domain=domain,
                askey=askey,
            )
            self._publish_status(force=True)
        return {"ok": True, "changed": bool(result.changed), "restarted": bool(result.restarted)}

    def _norm_askey(self, value: Any) -> str:
        askey = str(value or "").strip().lower()
        if not askey:
            raise ServiceError("Не указан askey")
        if askey not in self.ASKEY_ALL:
            raise ServiceError(f"Неизвестный askey: {askey}")
        return askey

    # ==================== blocked ====================

    def blocked_list(self, *, filter_text: str = "") -> dict[str, Any]:
        """GET /api/blocked?filter= → {items: [{domain, strategies, user_done}], counts}.

        Контракт агрегирует блокировки по домену без askey; askey по умолчанию
        у блокировок — "tls" (у донора блокировки применяются ко всем TCP-профилям).
        """
        from orch.domain.managed_lists_workflow import reload_blocked_snapshot

        runner = self.ensure_runner()
        snapshot = reload_blocked_snapshot(orchestra=self, runner=runner, askey_all=self.ASKEY_ALL)
        self._remember_direct_blocked(snapshot)

        by_domain: dict[str, dict[str, Any]] = {}
        counts = {"total": 0, "user": 0, "default": 0}
        for item in snapshot.items:
            entry = by_domain.setdefault(item.hostname, {"strategies": set(), "user_done": False})
            entry["strategies"].add(int(item.strategy))
            if item.is_default:
                counts["default"] += 1
            else:
                entry["user_done"] = True
                counts["user"] += 1
            counts["total"] += 1

        needle = str(filter_text or "").strip().lower()
        items: list[dict[str, Any]] = []
        for domain, entry in by_domain.items():
            if needle and needle not in domain.lower():
                continue
            items.append(
                {
                    "domain": domain,
                    "strategies": sorted(entry["strategies"]),
                    "user_done": bool(entry["user_done"]),
                }
            )
        items.sort(key=lambda entry: entry["domain"].lower())
        counts["domains"] = len(by_domain)
        counts["shown"] = len(items)
        return {"items": items, "counts": counts}

    def block_strategy(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/blocked {domain, strategy} — запрет стратегии (+рестарт если шёл)."""
        payload = payload or {}
        domain = _norm_domain(payload.get("domain"))
        strategy = _norm_strategy(payload.get("strategy"))
        from orch.domain.managed_lists_workflow import add_blocked_strategy

        with self._op_lock:
            runner = self.ensure_runner()
            result = add_blocked_strategy(runner=runner, domain=domain, strategy=strategy, askey="tls")
            if result.changed:
                # Файлы списков общие для всех экземпляров: primary пересобрал свой
                # runtime-конфиг сам, живым «вторым» нужен HUP — как у whitelist.
                self._hup_other_engines(runner)
            self._publish_status(force=True)
        return {"ok": True, "changed": bool(result.changed), "restarted": bool(result.restarted)}

    def unblock_strategy(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """DELETE /api/blocked {domain, strategy} — снять запрет (+рестарт если шёл)."""
        payload = payload or {}
        domain = _norm_domain(payload.get("domain"))
        strategy = _norm_strategy(payload.get("strategy"))
        from orch.domain.managed_lists_workflow import remove_blocked_strategy

        with self._op_lock:
            runner = self.ensure_runner()
            result = remove_blocked_strategy(
                runner=runner, hostname=domain, strategy=strategy, askey="tls"
            )
            if result.changed:
                self._hup_other_engines(runner)
            self._publish_status(force=True)
        return {"ok": True, "changed": bool(result.changed), "restarted": bool(result.restarted)}

    # ==================== whitelist ====================

    def whitelist_list(self) -> dict[str, Any]:
        """GET /api/whitelist → {default: [..], user: [..]}."""
        entries = self.ensure_runner().get_whitelist() or []
        default_domains = [str(entry.get("domain", "")) for entry in entries if entry.get("is_default")]
        user_domains = [str(entry.get("domain", "")) for entry in entries if not entry.get("is_default")]
        return {"default": default_domains, "user": user_domains}

    def whitelist_add(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/whitelist {domain} — регенерация whitelist + hup живого движка."""
        domain = _norm_domain((payload or {}).get("domain"))
        runner = self.ensure_runner()
        changed = bool(runner.add_to_whitelist(domain))
        if changed:
            self._hup_other_engines(runner)
        return {"ok": True, "changed": changed, "restarted": False}

    def whitelist_remove(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """DELETE /api/whitelist {domain} — регенерация whitelist + hup живого движка."""
        domain = _norm_domain((payload or {}).get("domain"))
        runner = self.ensure_runner()
        changed = bool(runner.remove_from_whitelist(domain))
        if changed:
            self._hup_other_engines(runner)
        return {"ok": True, "changed": changed, "restarted": False}

    # ==================== игровые серверы (группа game) ====================

    def _game_collector(self) -> Any:
        """Ленивый коллектор автообнаружения игровых серверов (None при сбое)."""
        collector = self._game_collector_obj
        if collector is not None:
            return collector
        try:
            from orch.core.game_servers import GameServerCollector

            collector = GameServerCollector()
        except Exception as exc:
            log(f"game-servers: коллектор недоступен ({exc})", "DEBUG")
            return None
        self._game_collector_obj = collector
        return collector

    def _note_game_server(self, proc: str, line: str) -> str | None:
        """Строка лога -> возможно новый игровой сервер в game-servers.ipset.

        Точка вызова — обработчик per-process атрибуции (``_on_output``,
        docs/probe-driven-learning.md §5): процесс-инициатор берётся из хвоста
        `` pid=<N>`` той же строки ``dpi desync``, адрес назначения — из её
        ``dst=``. Решение принимает чистая
        ``core.game_servers.classify_game_server`` по профилю ``[game]`` из
        config.toml; здесь только запись в список и HUP живого движка (чтобы
        включённая группа ``game`` увидела новый IP без рестарта).
        """
        collector = self._game_collector()
        if collector is None or not collector.enabled:
            return None
        from orch.core.log_parser import desync_connection

        target = desync_connection(line)
        if target is None:
            return None
        remote_ip, dst_port = target
        added = collector.note(proc, dst_port, remote_ip)
        if added:
            self._hup_running_engine_lists()
        return added

    def game_servers_list(self) -> dict[str, Any]:
        """GET /api/game-servers → список серверов + связанные настройки групп."""
        from orch.core import direct_first, game_servers
        from orch.infra.config import get_config

        try:
            path = game_servers.ensure_file()
            entries = game_servers.read_entries(path)
            file_name = str(path)
        except OSError as exc:
            log(f"game-servers: список недоступен ({exc})", "WARNING")
            entries = []
            file_name = str(game_servers.game_servers_path())
        cfg = get_config()
        spec = direct_first.spec_from_config(cfg)
        profile = game_servers.profile_from_config(cfg)
        try:
            from orch.core import lua_priors

            group_lock = {
                "enabled": bool(lua_priors.game_lock_enabled(cfg)),
                "unlock_fails": int(lua_priors.game_lock_unlock_fails(cfg)),
                "group_key": lua_priors.GAME_LOCK_GROUP_KEY,
                "unlocked_file": str(lua_priors.game_unlock_file_path()),
                "unlocked": lua_priors.read_game_unlocked_servers(),
            }
        except Exception as exc:
            log(f"game-servers: групповой лок недоступен ({exc})", "WARNING")
            group_lock = {
                "enabled": False,
                "unlock_fails": 3,
                "group_key": "orchgame",
                "unlocked_file": "",
                "unlocked": [],
            }
        return {
            "file": file_name,
            "entries": entries,
            "count": len(entries),
            "group_lock": group_lock,
            "direct_first": {
                "enabled": bool(spec.enabled),
                "groups": list(spec.groups),
                "period_sec": int(spec.period_sec),
                "proto": ",".join(spec.protos),
                # связка списка с direct-first: цель из списка считается группой "game"
                "game_group_active": direct_first.GAME_GROUP in spec.groups,
            },
            "detection": {
                "enabled": bool(profile.enabled),
                "processes": list(profile.processes),
                "ports": list(profile.ports),
                "exclude_ports": list(profile.exclude_ports),
            },
        }

    def game_servers_add(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/game-servers ``{ip}`` — дописать сервер + HUP живого движка."""
        from orch.core import game_servers

        body = payload or {}
        raw = body.get("ip", body.get("entry", body.get("value")))
        changed = game_servers.add_entry(raw)  # ValueError на мусор -> 400
        if changed:
            self._hup_running_engine_lists()
        return {
            "ok": True,
            "changed": bool(changed),
            "restarted": False,
            "entries": game_servers.read_entries(),
        }

    def game_servers_remove(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """DELETE /api/game-servers ``{ip}`` — убрать сервер + HUP живого движка."""
        from orch.core import game_servers

        body = payload or {}
        raw = body.get("ip", body.get("entry", body.get("value")))
        changed = game_servers.remove_entry(raw)  # ValueError на мусор -> 400
        if changed:
            self._hup_running_engine_lists()
            collector = self._game_collector()
            if collector is not None:
                collector.reset_cache()
        return {
            "ok": True,
            "changed": bool(changed),
            "restarted": False,
            "entries": game_servers.read_entries(),
        }

    # ==================== рейтинги / история ====================

    def ratings(
        self, limit: int = 100, q: str = "", *, include: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return the top ratings plus any remembered domain rows when unfiltered."""
        from orch.domain.ratings_workflow import load_orchestra_ratings_state

        state = load_orchestra_ratings_state(self.ensure_runner())
        history = state.history or {}
        needle = q.strip().casefold()
        rows: list[dict[str, Any]] = []
        for domain, strategies in history.items():
            if needle and needle not in domain.casefold():
                continue
            entries = [
                {
                    "strategy": int(strategy),
                    "successes": int(data.get("successes") or 0),
                    "failures": int(data.get("failures") or 0),
                    "rate": int(data.get("rate") or 0),
                }
                for strategy, data in (strategies or {}).items()
            ]
            entries.sort(key=lambda entry: (entry["rate"], entry["successes"]), reverse=True)
            rows.append({"domain": domain, "entries": entries})
        rows.sort(key=lambda row: (
            -sum(entry["successes"] for entry in row["entries"]), row["domain"].casefold(),
        ))
        try:
            row_limit = int(limit)
        except (TypeError, ValueError):
            row_limit = 100
        row_limit = max(1, min(row_limit, 1000))
        selected = rows[:row_limit]
        if include and not needle:
            remembered = {domain for domain in include[:100] if 0 < len(domain) <= 253}
            selected.extend(row for row in rows[row_limit:] if row["domain"] in remembered)
            selected.sort(key=lambda row: (
                -sum(entry["successes"] for entry in row["entries"]), row["domain"].casefold(),
            ))
        return {"rows": selected, "total": len(history), "matched": len(rows)}

    def history_clear(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """DELETE /api/history {domain?} — очистить историю (частично/полностью).

        История подаётся движку только при старте (learned-strategies.lua),
        поэтому рестарт движка не требуется.
        """
        payload = payload or {}
        runner = self.ensure_runner()
        domain = str(payload.get("domain") or "").strip().lower()
        history: dict[str, Any] = getattr(runner.locked_manager, "strategy_history", {})
        if domain:
            from orch.infra.storage import remove_orchestra_history_target

            remove_orchestra_history_target(domain)
            removed = 1 if history.pop(domain, None) is not None else 0
            dirty = getattr(runner.locked_manager, "_dirty_history_targets", None)
            if isinstance(dirty, set):
                dirty.discard(domain)
        else:
            from orch.infra.storage import clear_orchestra_history

            clear_orchestra_history()
            removed = len(history)
            history.clear()
        return {"ok": True, "removed": int(removed), "restarted": False}

    # ==================== настройки ====================

    def _locks_thresholds(self) -> tuple[int, int]:
        """Пороги LOCK-фейлов из [locks] config.toml (дефолты 3/1 — как у полей runner'а).

        Сам runner читает секцию при создании (orchestra_runner.__init__); здесь —
        для settings_get. Мутация через API ставит поля живому runner'у напрямую.
        """
        try:
            from orch.infra.config import get_config

            cfg = get_config()
            tcp = int(getattr(cfg, "lock_fails_tcp", _LOCK_FAILS_TCP_DEFAULT))
            udp = int(getattr(cfg, "lock_fails_udp", _LOCK_FAILS_UDP_DEFAULT))
        except Exception:
            tcp, udp = _LOCK_FAILS_TCP_DEFAULT, _LOCK_FAILS_UDP_DEFAULT
        return max(1, tcp), max(1, udp)

    def settings_get(self) -> dict[str, Any]:
        """GET /api/settings — точный формат из docs/api-contract.md + priors_* из config.toml."""
        from orch.infra.config import get_config

        storage = self._storage()
        host, port = self._host_port()
        cfg = get_config()
        tcp, udp = self._locks_thresholds()
        return {
            "strict_detection": bool(storage.get_orchestra_strict_detection()),
            "keep_debug_file": bool(storage.get_orchestra_keep_debug_file()),
            "auto_restart_on_discord_fail": bool(storage.get_orchestra_auto_restart_on_discord_fail()),
            "discord_fails_for_restart": int(storage.get_orchestra_discord_fails_for_restart()),
            "lock_successes": int(storage.get_orchestra_lock_successes()),
            "unlock_fails": int(storage.get_orchestra_unlock_fails()),
            "lock_fails_tcp": tcp,
            "lock_fails_udp": udp,
            "host": host,
            "port": port,
            "priors_enabled": bool(cfg.priors_enabled),
            "priors_park_after_fails": int(cfg.priors_park_after_fails),
            "priors_park_hours": float(cfg.priors_park_hours),
        }

    def settings_update(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """PUT /api/settings — частичное обновление; авто-поля живого runner'а — сразу.

        Маппинг ключей и живое применение — как в донорском
        settings/dpi/commands.py::set_orchestra_setting (включая алиасы ключей
        донора: debug_file / auto_restart_discord / discord_fails).
        """
        payload = payload or {}
        storage = self._storage()
        runner = self.ensure_runner()
        applied: list[str] = []
        for raw_key, value in payload.items():
            key = str(raw_key or "").strip().lower()
            if key in ("strict_detection",):
                storage.set_orchestra_strict_detection(bool(value))
                _call_runner_method_or_field(runner, "set_strict_detection", ("strict_detection",), bool(value))
            elif key in ("keep_debug_file", "debug_file"):
                storage.set_orchestra_keep_debug_file(bool(value))
                _call_runner_method_or_field(runner, "set_keep_debug_file", ("keep_debug_file",), bool(value))
            elif key in ("auto_restart_on_discord_fail", "auto_restart_discord"):
                storage.set_orchestra_auto_restart_on_discord_fail(bool(value))
                _set_runner_field_any(runner, ("auto_restart_on_discord_fail",), bool(value))
            elif key in ("discord_fails_for_restart", "discord_fails"):
                number = _norm_int_positive(value, key)
                storage.set_orchestra_discord_fails_for_restart(number)
                # Грабля донора: поле runner'а реально называется discord_fails_threshold.
                _set_runner_field_any(runner, ("discord_fails_for_restart", "discord_fails_threshold"), number)
            elif key == "lock_successes":
                number = _norm_int_positive(value, key)
                storage.set_orchestra_lock_successes(number)
                _set_runner_field_any(runner, ("lock_successes_threshold",), number)
            elif key == "unlock_fails":
                number = _norm_int_positive(value, key)
                storage.set_orchestra_unlock_fails(number)
                _set_runner_field_any(runner, ("unlock_fails_threshold",), number)
            elif key in ("lock_fails_tcp", "lock_fails_udp"):
                # Пороги LOCK-фейлов живут в [locks] config.toml (как [priors]/[probes]);
                # живой runner получает значение сразу. Клампим по границам секции ДО
                # записи и в файл, и в runner — иначе значения расползаются.
                number = _norm_int_positive(value, key)
                bounds = self._CONFIG_TOML_ALLOWED["locks"][key][1]
                number = max(bounds[0], min(bounds[1], number))
                self._update_config_toml_section("locks", {key: number})
                _set_runner_field_any(runner, (key,), number)
            elif key in ("host", "port"):
                raise ServiceError("host/port меняются только в config.toml (через API — чтение)")
            elif key in ("priors_enabled", "priors_park_after_fails", "priors_park_hours"):
                # Секция [priors] живёт в config.toml — пишем туда (как [probes]).
                self._update_config_toml_section("priors", {key.removeprefix("priors_"): value})
            else:
                raise ServiceError(f"Неизвестная настройка: {raw_key}")
            applied.append(key)
        return {"ok": True, "applied": applied}


    # ==================== пробы (probes) ====================

    def _park_manager_or_new(self) -> Any:
        """Живой ParkManager сервиса или временный (для API-операций вне start())."""
        park = self._park_manager
        if park is not None:
            return park
        from orch.core.parking import ParkManager

        return ParkManager()

    def probes_status(self) -> dict[str, Any]:
        """GET /api/probes/status → {enabled, running, last_cycle, targets_probed, network_profile, direct_ok_count}."""

        prober = self._prober
        if prober is not None:
            status = prober.status()
        else:
            from orch.service.probes import Prober

            status = Prober(bus=self._bus).status()
        # direct-first: чип «⚡ direct-ok: N» в UI читает это поле из /api/probes/status.
        from orch.core import direct as core_direct

        status["direct_ok_count"] = len(core_direct.get_direct_ok())
        return status

    def probes_results(self, limit: int = 200, mode: str = "") -> list[dict[str, Any]]:
        """GET /api/probes/results?limit=&mode= → секция probe_results, новые первыми."""
        storage = self._storage()
        data = storage.get_json_section(storage.SECTION_PROBE_RESULTS, [])
        if not isinstance(data, list):
            return []
        items = [entry for entry in data if isinstance(entry, dict)]
        mode = str(mode or "").strip().lower()
        if mode in ("baseline", "verified"):
            items = [entry for entry in items if str(entry.get("mode")) == mode]
        try:
            row_limit = max(1, min(int(limit), 500))
        except (TypeError, ValueError):
            row_limit = 200
        return [dict(entry) for entry in reversed(items)][:row_limit]

    def probes_run(self, timeout_sec: float = 60.0) -> dict[str, Any]:
        """POST /api/probes/run → один цикл синхронно (с таймаутом) → {n, ok}."""
        from orch.service.probes import Prober

        prober = self._prober if self._prober is not None else Prober(bus=self._bus)
        summary = prober.run_cycle_sync(timeout_sec=timeout_sec)
        return {"n": int(summary.get("n") or 0), "ok": int(summary.get("ok_count") or 0)}

    def probes_check(self, target: Any, mode: Any = "baseline") -> dict[str, Any]:
        """POST /api/probes/check {target, mode} — ручная синхронная одна проба (п.4 семантики).

        Синхронно выполняет одну пробу (``Prober.probe_one_sync`` / фолбэк ``_probe``),
        пишет результат в секцию ``probe_results`` (ring, cap 500) + bus ``probe_result`` +
        ``priors.note_result``; для mode=baseline применяет direct_ok-логику
        (ok → ``direct_ok[target]`` + перегенерация learned lua, fail → снять direct_ok),
        но только если проба реально шла мимо движка (``port_source == "baseline_pool"``).
        Возвращает ``{"ok": True, "result": {...}}`` — полный dict результата пробы.
        """
        target = _norm_domain(target).rstrip(".")
        if not target:
            raise ServiceError("Не указан домен")
        mode = str(mode or "baseline").strip().lower()
        if mode not in ("baseline", "verified"):
            raise ServiceError(f"Некорректный режим пробы: {mode!r} (ожидается baseline|verified)")
        from orch.service.probes import PROBE_RESULTS_CAP, Prober

        prober = self._prober if self._prober is not None else Prober(bus=self._bus)
        # probe_one_sync (нативный) сам пишет результат: probe_results + bus + priors.
        native = callable(getattr(prober, "probe_one_sync", None))
        result = dict(self._probe_one_sync(prober, target, mode))
        result.setdefault("ts", time.time())
        result.setdefault("target", target)
        result.setdefault("mode", mode)
        askey = self._askey_of_locked(target)
        if not native:
            # Фолбэк на _probe результат сам не пишет — пишем вручную (п.4).
            try:
                storage = self._storage()
                existing = storage.get_json_section(storage.SECTION_PROBE_RESULTS, [])
                if not isinstance(existing, list):
                    existing = []
                existing.append(result)
                storage.set_json_section(storage.SECTION_PROBE_RESULTS, existing[-PROBE_RESULTS_CAP:])
            except Exception as exc:
                log(f"probes_check: probe_results не записан: {exc}", "ERROR")
            try:
                self._bus.publish("probe_result", dict(result))
            except Exception:
                pass
            try:
                from orch.core import priors as priors_mod

                note = getattr(priors_mod, "note_result", None)
                if callable(note):
                    if mode == "verified" and result.get("strategy") is not None:
                        group_fn = getattr(priors_mod, "group_for_host", None)
                        group = str(group_fn(target) if callable(group_fn) else target)
                        note(group, askey, int(result["strategy"]), bool(result.get("ok")))
                    else:
                        profile = "default"
                        storage = self._storage()
                        data = storage.get_json_section(storage.SECTION_PRIORS, {}) or {}
                        if isinstance(data, dict) and data.get("network_profile"):
                            profile = str(data["network_profile"])
                        note(f"net:{profile}", "probe", -1, bool(result.get("ok")))
            except Exception as exc:
                log(f"probes_check: priors.note_result не записан: {exc}", "DEBUG")
        # direct_ok-логика (п.4): только для baseline-режима и только если проба реально
        # шла мимо движка (порт из baseline-пула). Ephemeral-проба (пул исчерпан) идёт
        # через движок — ни ok, ни fail про прямой доступ ничего не говорят.
        if mode == "baseline":
            if not self._probe_is_baseline_isolated(result):
                log(
                    f"probes_check: {target} — baseline-проба ушла через движок "
                    f"(port_source={result.get('port_source')}), direct_ok не трогаем",
                    "DEBUG",
                )
            else:
                from orch.core import direct as core_direct

                previous_mode = core_direct.get_mode(target)
                if result.get("ok"):
                    core_direct.set_direct_ok(target, askey)
                    self._publish(
                        "direct_ok",
                        {
                            "target": target,
                            "askey": askey,
                            "direct_ok": True,
                            "mode": core_direct.MODE_DIRECT,
                        },
                    )
                    self._apply_direct_ok_change(target)
                    if previous_mode != core_direct.MODE_DIRECT:
                        self._publish_direct_log(
                            f"[DIRECT] {target} — {self._probe_ok_reason(result)}, цель на pass",
                            "direct",
                        )
                elif previous_mode is not None:
                    core_direct.remove_direct_ok(target)
                    self._publish(
                        "direct_ok",
                        {
                            "target": target,
                            "askey": askey,
                            "direct_ok": False,
                            "mode": previous_mode or core_direct.MODE_DIRECT,
                        },
                    )
                    self._apply_direct_ok_change(target)
        return {"ok": True, "result": result}

    def probes_config_get(self) -> dict[str, Any]:
        """GET /api/probes/config → текущая секция [probes] (из кэшированного конфига)."""
        from orch.infra.config import get_config

        cfg = get_config()
        return {
            "enabled": bool(cfg.probes_enabled),
            "interval_sec": int(cfg.probes_interval_sec),
            "concurrency": int(cfg.probes_concurrency),
            "timeout_sec": int(cfg.probes_timeout_sec),
            "max_targets": int(cfg.probes_max_targets),
            "baseline_local_port_min": int(cfg.probes_baseline_port_min),
            "baseline_local_port_max": int(cfg.probes_baseline_port_max),
            "doh_endpoints": list(cfg.probes_doh_endpoints),
            "public_ip_endpoints": list(cfg.probes_public_ip_endpoints),
        }

    # Допустимые ключи секций config.toml, editable через API.
    _CONFIG_TOML_ALLOWED: dict[str, dict[str, tuple[str, Any]]] = {
        "probes": {
            "enabled": ("bool", None),
            "interval_sec": ("int", (5, 3600)),
            "concurrency": ("int", (1, 128)),
            "timeout_sec": ("int", (1, 60)),
            "max_targets": ("int", (1, 500)),
            "baseline_local_port_min": ("int", (1024, 65535)),
            "baseline_local_port_max": ("int", (1024, 65535)),
            "doh_endpoints": ("str_list", None),
            "public_ip_endpoints": ("str_list", None),
        },
        "priors": {
            "enabled": ("bool", None),
            "park_after_fails": ("int", (1, 10000)),
            "park_hours": ("float", (0.0, 720.0)),
            "beta_prior": ("float", (0.0, 100.0)),
        },
        "locks": {
            # Границы как в AppConfig (infra/config.py: minimum=1, maximum=10000).
            "lock_fails_tcp": ("int", (1, 10000)),
            "lock_fails_udp": ("int", (1, 10000)),
        },
        "process_rules": {
            "enabled": ("bool", None),
            "interval_sec": ("float", (0.5, 3600.0)),
            # [[process_rules.rules]] — array of tables {name, pattern, enabled}.
            "rules": ("rule_list", None),
            # [process_rules.policies] — {имя процесса: "auto"|"pass"|"strategy:N"}
            # (docs/process-attribution.md §3; валидация — core/pid_rules).
            "policies": ("policy_map", None),
        },
    }

    def _update_config_toml_section(self, section: str, payload: dict[str, Any]) -> list[str]:
        """Валидирует payload по allowed-map секции и атомарно пишет её в config.toml + reload_config()."""
        with self._config_write_lock:
            return self._update_config_toml_section_locked(section, payload)

    def _update_config_toml_section_locked(self, section: str, payload: dict[str, Any]) -> list[str]:
        import tomllib

        import tomli_w

        from orch.infra.config import config_path, reload_config

        allowed = self._CONFIG_TOML_ALLOWED.get(section)
        if allowed is None:
            raise ServiceError(f"Секция config.toml недоступна для записи: {section}")
        payload = payload or {}
        file_path = config_path()
        raw: dict[str, Any] = {}
        if file_path.is_file():
            try:
                with open(file_path, "rb") as handle:
                    loaded = tomllib.load(handle)
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, tomllib.TOMLDecodeError) as exc:
                raise ServiceError(f"config.toml не читается: {exc}") from None
        section_raw = raw.get(section) if isinstance(raw.get(section), dict) else {}
        section_raw = dict(section_raw)
        applied: list[str] = []
        for key, value in payload.items():
            name = str(key or "").strip()
            if name not in allowed:
                raise ServiceError(f"Неизвестная настройка [{section}]: {key}")
            kind, bounds = allowed[name]
            if kind == "bool":
                section_raw[name] = bool(value)
            elif kind == "int":
                try:
                    number = int(value)
                except (TypeError, ValueError):
                    raise ServiceError(f"Некорректное числовое значение [{section}].{name}: {value!r}") from None
                if bounds is not None:
                    number = max(bounds[0], min(bounds[1], number))
                section_raw[name] = number
            elif kind == "float":
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    raise ServiceError(f"Некорректное числовое значение [{section}].{name}: {value!r}") from None
                if bounds is not None:
                    number = max(bounds[0], min(bounds[1], number))
                section_raw[name] = number
            elif kind == "rule_list":
                # Список правил (list of tables): валидация name/regex/уникальность.
                section_raw[name] = _normalize_rule_list(value)
            elif kind == "policy_map":
                # Политика по процессам: имя/значение проверяет core/pid_rules,
                # включая номер стратегии против runtime-конфига движка.
                from orch.core import pid_rules

                section_raw[name] = pid_rules.validate_policies(
                    value, max_strategy=pid_rules.max_strategy_number()
                )
            else:  # str_list
                if not isinstance(value, (list, tuple)):
                    raise ServiceError(f"[{section}].{name} должен быть списком строк")
                items = [str(item).strip() for item in value if str(item).strip()]
                section_raw[name] = items
            applied.append(name)
        raw[section] = section_raw
        try:
            tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
            tmp_path.write_text(tomli_w.dumps(raw), encoding="utf-8")
            tmp_path.replace(file_path)
        except OSError as exc:
            raise ServiceError(f"Не удалось записать config.toml: {exc}") from None
        reload_config()
        return applied

    def probes_config_update(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """PUT /api/probes/config → обновляет секцию [probes] в config.toml + reload_config()."""
        applied = self._update_config_toml_section("probes", payload or {})
        return {"ok": True, "applied": applied, "config": self.probes_config_get()}

    # ==================== приоры (priors) ====================

    def priors_get(self) -> dict[str, Any]:
        """GET /api/priors → {network_profile, groups} из секции priors."""
        storage = self._storage()
        data = storage.get_json_section(storage.SECTION_PRIORS, {})
        if not isinstance(data, dict):
            data = {}
        groups = data.get("groups")
        return {
            "network_profile": str(data.get("network_profile") or "default"),
            "groups": groups if isinstance(groups, dict) else {},
        }

    def priors_reset(self) -> dict[str, Any]:
        """POST /api/priors/reset → очистить группы приоров (network_profile сохраняем)."""
        storage = self._storage()
        current = self.priors_get()
        storage.set_json_section(
            storage.SECTION_PRIORS,
            {"network_profile": current["network_profile"], "groups": {}},
        )
        return {"ok": True}

    def priors_detect_network(self) -> dict[str, Any]:
        """POST /api/priors/detect_network → пересчитать network_profile и записать в секцию."""
        profile: str
        try:
            from orch.core.priors import detect_network_profile  # type: ignore

            profile = str(detect_network_profile())
        except ImportError:
            # Модуль priors ещё не собран: фолбэк — public IP -> "ip:<ip>".
            from orch.service.probes import fetch_public_ip

            ip = fetch_public_ip()
            profile = f"ip:{ip}" if ip else "default"
        except Exception as exc:
            raise ServiceError(f"detect_network_profile не отработал: {exc}") from None
        storage = self._storage()
        current = self.priors_get()
        storage.set_json_section(
            storage.SECTION_PRIORS,
            {"network_profile": profile, "groups": current["groups"]},
        )
        return {"ok": True, "network_profile": profile}

    # ==================== парковка (parked) ====================

    def parked_list(self) -> dict[str, Any]:
        """GET /api/parked → {active, expired} из ParkManager.list_parked()."""
        return self._park_manager_or_new().list_parked()

    def parked_unpark(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/parked/unpark {target} → снять парковку вручную."""
        target = _norm_domain((payload or {}).get("target"))
        removed = bool(self._park_manager_or_new().unpark(target))
        return {"ok": True, "unparked": removed, "target": target}

    # ==================== process rules (исключение процессов из движка) ====================

    def _hup_running_engine_lists(self) -> None:
        """hup_callback резолвера: попросить живой движок перечитать файлы списков.

        Тот же метод runner'а, что и для whitelist (orchestra_runner
        ._reload_running_engine_lists → reload_own_engine_lists_runtime → HUP).
        Файлы списков общие для всех экземпляров, поэтому перечитывать должен
        каждый живой ([engines]); при одном движке список ровно из него.
        """
        try:
            handlers = 0
            for runner in self._engine_runners(self.ensure_runner()):
                method = getattr(runner, "_reload_running_engine_lists", None)
                if callable(method):
                    method()
                    handlers += 1
            if handlers:
                return
            from orch.infra.winws_engine import reload_own_engine_lists_runtime

            reload_own_engine_lists_runtime()
        except Exception as exc:
            log(f"process-rules: hup движка не отправлен: {exc}", "WARNING")

    def _hup_other_engines(self, primary: Any) -> None:
        """HUP остальным экземплярам после пересборки общих файлов списков.

        whitelist.txt общий (user/lua/whitelist.txt): primary уже попросил себя
        перечитать внутри add_to_whitelist/remove_from_whitelist, остальные живые
        экземпляры иначе жили бы со старым набором. При одном движке — no-op.
        """
        for runner in self._engine_runners(primary):
            if runner is None or runner is primary:
                continue
            method = getattr(runner, "_reload_running_engine_lists", None)
            if not callable(method):
                continue
            try:
                method()
            except Exception as exc:
                log(f"[engines] hup экземпляра не отправлен: {exc}", "WARNING")

    def _build_process_resolver(self) -> Any:
        """Создаёт ProcessRulesResolver; None, если модуль core/process_rules ещё не собран."""
        if ProcessRulesResolver is None:
            return None
        kwargs: dict[str, Any] = {"hup_callback": self._hup_running_engine_lists, "bus": self._bus}
        try:
            return ProcessRulesResolver(**kwargs)
        except TypeError:
            # На случай отличий сигнатуры параллельного модуля — кладём поля атрибутами.
            resolver = ProcessRulesResolver()
            for name, value in kwargs.items():
                setattr(resolver, name, value)
            return resolver

    def _recreate_process_resolver(self) -> None:
        """Пересоздаёт резолвер после изменения [process_rules] (stop/start с новыми правилами)."""
        old = self._process_resolver
        self._process_resolver = None
        if old is not None:
            try:
                old.stop()
            except Exception as exc:
                log(f"process-rules: stop старого резолвера упал: {exc}", "WARNING")
        if not self._started:
            return
        try:
            from orch.infra.config import get_config

            cfg = get_config()
        except Exception:
            cfg = None
        if cfg is None or not bool(getattr(cfg, "process_rules_enabled", False)):
            return
        try:
            resolver = self._build_process_resolver()
            if resolver is not None:
                resolver.start()
                self._process_resolver = resolver
                log("ProcessRulesResolver пересоздан и запущен", "INFO")
        except Exception as exc:
            log(f"process-rules: резолвер не пересоздан: {exc}", "ERROR")

    @staticmethod
    def _read_config_toml_raw() -> dict[str, Any]:
        """Сырой dict config.toml (истина для мутаций секций); пустой dict при любой ошибке."""
        import tomllib

        from orch.infra.config import config_path

        file_path = config_path()
        if not file_path.is_file():
            return {}
        try:
            with open(file_path, "rb") as handle:
                loaded = tomllib.load(handle)
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, tomllib.TOMLDecodeError):
            return {}

    def _current_process_rules(self) -> list[dict[str, Any]]:
        """Текущий список правил из файла config.toml ([[process_rules.rules]])."""
        raw = self._read_config_toml_raw()
        section = raw.get("process_rules")
        if not isinstance(section, dict):
            return []
        rules = section.get("rules")
        if not isinstance(rules, (list, tuple)):
            return []
        return [_rule_to_dict(rule) for rule in rules]

    def process_rules_list(self) -> dict[str, Any]:
        """GET /api/process-rules → {enabled, interval_sec, rules: [{name, pattern, enabled}]} из get_config()."""
        from orch.infra.config import get_config

        cfg = get_config()
        enabled = getattr(cfg, "process_rules_enabled", None)
        interval_sec = getattr(cfg, "process_rules_interval_sec", None)
        rules_raw = getattr(cfg, "process_rules_rules", None)
        if enabled is None or interval_sec is None or rules_raw is None:
            # Полей ещё нет в AppConfig (config.py дописывается параллельно) — читаем секцию из файла.
            section = self._read_config_toml_raw().get("process_rules")
            if not isinstance(section, dict):
                section = {}
            if enabled is None:
                enabled = bool(section.get("enabled", False))
            if interval_sec is None:
                interval_sec = float(section.get("interval_sec", 2.0) or 2.0)
            if rules_raw is None:
                rules_raw = section.get("rules") or []
        rules = [_rule_to_dict(rule) for rule in (rules_raw or [])]
        return {
            "enabled": bool(enabled),
            "interval_sec": float(interval_sec),
            "rules": rules,
        }

    def _apply_process_rules_section(self, section_payload: dict[str, Any]) -> list[str]:
        """Пишет секцию [process_rules] в config.toml (атомарно) + reload_config + пересоздание резолвера."""
        applied = self._update_config_toml_section("process_rules", section_payload)
        self._recreate_process_resolver()
        return applied

    def process_rules_save(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """PUT /api/process-rules {rules: [...], enabled?, interval_sec?} → перезапись секции [process_rules]."""
        payload = payload or {}
        section_payload: dict[str, Any] = {}
        if "rules" in payload:
            section_payload["rules"] = payload.get("rules") or []
        if "enabled" in payload:
            section_payload["enabled"] = bool(payload.get("enabled"))
        if "interval_sec" in payload:
            section_payload["interval_sec"] = payload.get("interval_sec")
        if not section_payload:
            raise ServiceError("Пустое обновление: ожидается rules и/или enabled и/или interval_sec")
        applied = self._apply_process_rules_section(section_payload)
        return {"ok": True, "applied": applied, "config": self.process_rules_list()}

    def process_rules_add(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/process-rules/add {name, pattern, enabled?} — новое правило (полный список через save)."""
        payload = payload or {}
        name = str(payload.get("name") or "").strip()
        pattern = str(payload.get("pattern") or "").strip()
        if not name:
            raise ServiceError("Не указано имя правила (name)")
        if not pattern:
            raise ServiceError(f"Не указан pattern для правила {name}")
        enabled = bool(payload.get("enabled", True))
        rules = self._current_process_rules()
        if any(rule["name"] == name for rule in rules):
            raise ServiceError(f"Правило уже существует: {name}")
        rule = {"name": name, "pattern": pattern, "enabled": enabled}
        rules.append(rule)
        applied = self._apply_process_rules_section({"rules": rules})
        return {"ok": True, "applied": applied, "rule": rule, "config": self.process_rules_list()}

    def process_rules_remove(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/process-rules/remove {name} — удалить правило (полный список через save)."""
        name = str((payload or {}).get("name") or "").strip()
        if not name:
            raise ServiceError("Не указано имя правила (name)")
        rules = self._current_process_rules()
        remaining = [rule for rule in rules if rule["name"] != name]
        if len(remaining) == len(rules):
            raise ServiceError(f"Правило не найдено: {name}")
        applied = self._apply_process_rules_section({"rules": remaining})
        return {"ok": True, "applied": applied, "removed": name, "config": self.process_rules_list()}

    def process_rules_toggle(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """POST /api/process-rules/toggle {name, enabled?} — вкл/выкл правила (без enabled — инвертировать)."""
        payload = payload or {}
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ServiceError("Не указано имя правила (name)")
        rules = self._current_process_rules()
        target: dict[str, Any] | None = None
        for rule in rules:
            if rule["name"] == name:
                target = rule
                break
        if target is None:
            raise ServiceError(f"Правило не найдено: {name}")
        enabled = payload.get("enabled")
        target["enabled"] = (not target["enabled"]) if enabled is None else bool(enabled)
        applied = self._apply_process_rules_section({"rules": rules})
        return {"ok": True, "applied": applied, "rule": dict(target), "config": self.process_rules_list()}

    @staticmethod
    def _default_exclude_file() -> str | None:
        """Путь exclude-файла по умолчанию: data/lists/exclude-endpoints.ipset (см. docs/process-rules.md §6)."""
        try:
            from orch.infra.layout import get_lists_dir

            return str(Path(get_lists_dir()) / "exclude-endpoints.ipset")
        except Exception:
            return None

    @staticmethod
    def _exclude_file_mtime(exclude_file: str | None) -> float | None:
        if not exclude_file:
            return None
        try:
            return os.path.getmtime(exclude_file)
        except OSError:
            return None

    @staticmethod
    def _resolver_field(resolver: Any, raw: dict[str, Any], *names: str, default: Any = None) -> Any:
        """Первое непустое значение поля: сначала из status()-словаря резолвера, затем из атрибутов."""
        for name in names:
            if isinstance(raw, dict) and raw.get(name) is not None:
                return raw[name]
        for name in names:
            value = getattr(resolver, name, None)
            if value is not None:
                return value
        return default

    def process_rules_status(self) -> dict[str, Any]:
        """GET /api/process-rules/status → снимок резолвера (холостой, если резолвер None)."""
        from orch.infra.config import get_config

        try:
            enabled = bool(getattr(get_config(), "process_rules_enabled", False))
        except Exception:
            enabled = False
        resolver = self._process_resolver
        if resolver is None:
            exclude_file = self._default_exclude_file()
            return {
                "enabled": enabled,
                "running": False,
                "last_tick": None,
                "matched": {},
                "excluded_ips": 0,
                "excluded_ip_list": [],
                "exclude_file": exclude_file,
                "exclude_file_mtime": self._exclude_file_mtime(exclude_file),
                "hups_sent": 0,
            }
        raw: dict[str, Any] = {}
        status_fn = getattr(resolver, "status", None)
        if callable(status_fn):
            try:
                value = status_fn()
                if isinstance(value, dict):
                    raw = dict(value)
            except Exception:
                raw = {}
        is_running = getattr(resolver, "is_running", None)
        if callable(is_running):
            running = bool(is_running())
        else:
            running = bool(self._resolver_field(resolver, raw, "running", "_running", default=False))
        last_tick = self._resolver_field(resolver, raw, "last_tick", "_last_tick", default=None)
        matched_raw = self._resolver_field(resolver, raw, "matched", "matched_by_rule", default={}) or {}
        matched: dict[str, list[int]] = {}
        if isinstance(matched_raw, dict):
            for rule, pids in matched_raw.items():
                try:
                    matched[str(rule)] = sorted(int(pid) for pid in (pids or []))
                except (TypeError, ValueError):
                    matched[str(rule)] = []
        ip_list_raw = self._resolver_field(resolver, raw, "excluded_ip_list", "excluded_ips_list", default=None)
        excluded_raw = self._resolver_field(resolver, raw, "excluded_ips", "excluded_ip_count", default=None)
        if isinstance(excluded_raw, (list, set, tuple)):
            # Резолвер (core/process_rules.status()) отдаёт excluded_ips как список IP.
            if ip_list_raw is None:
                ip_list_raw = excluded_raw
            excluded_ips = len(excluded_raw)
        elif excluded_raw is not None:
            excluded_ips = int(excluded_raw)
        else:
            excluded_ips = len(ip_list_raw or [])
        try:
            ip_list = sorted(str(ip) for ip in (ip_list_raw or []))
        except TypeError:
            ip_list = [str(ip) for ip in (ip_list_raw or [])]
        exclude_file = self._resolver_field(resolver, raw, "exclude_file", "exclude_file_path", "_exclude_file")
        exclude_file = str(exclude_file) if exclude_file else self._default_exclude_file()
        mtime = self._resolver_field(resolver, raw, "exclude_file_mtime", "_exclude_file_mtime", default=None)
        if mtime is None:
            mtime = self._exclude_file_mtime(exclude_file)
        hups_sent = self._resolver_field(resolver, raw, "hups_sent", "_hups_sent", default=0)
        return {
            "enabled": enabled,
            "running": running,
            "last_tick": last_tick,
            "matched": matched,
            "excluded_ips": int(excluded_ips),
            "excluded_ip_list": ip_list[:50],
            "exclude_file": exclude_file,
            "exclude_file_mtime": mtime,
            "hups_sent": int(hups_sent or 0),
        }

    def process_rules_run(self) -> dict[str, Any]:
        """POST /api/process-rules/run → ручной цикл резолвера (run_once) → process_rules_status()."""
        resolver = self._process_resolver
        if resolver is None:
            resolver = self._build_process_resolver()
        if resolver is None:
            raise ServiceError(
                "Резолвер process-rules недоступен (фича выключена или модуль orch.core.process_rules не собран)"
            )
        run_once = getattr(resolver, "run_once", None)
        if not callable(run_once):
            raise ServiceError("Резолвер не поддерживает ручной цикл (run_once)")
        run_once()
        return self.process_rules_status()

    # ==================== политика по процессам (docs/process-attribution.md §5) ====================

    def processes_observed(self, limit: int = 500) -> dict[str, Any]:
        """GET /api/processes/observed → ``{processes: [{name, pid, connections, last_seen, policy}]}``.

        Источник — таблица ``process_observations`` (``infra/storage.py``), которую
        наполняют события лога с pid (контракт §4). Процессы без явной политики
        отдаются с ``policy="auto"`` (контракт §5), а не пропускаются.
        """
        from orch.core import pid_rules

        storage = self._storage()
        try:
            rows = storage.get_process_observations(limit=limit)
        except Exception as exc:
            raise ServiceError(f"Наблюдения процессов недоступны: {exc}") from None
        policies = pid_rules.get_policies()
        processes: list[dict[str, Any]] = []
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            processes.append(
                {
                    "name": name,
                    "pid": row.get("pid"),
                    "connections": int(row.get("connections") or 0),
                    "last_seen": str(row.get("last_seen") or ""),
                    "policy": pid_rules.policy_for(name, policies),
                }
            )
        return {"processes": processes}

    def note_process_seen(self, name: Any, pid: Any = None) -> None:
        """Положить наблюдение процесса в буфер памяти (без записи в sqlite).

        Вызывается из ``_on_output`` на каждую строку лога с известным процессом:
        строк "dpi desync" столько же, сколько соединений, поэтому в БД они едут
        пачкой (``flush_process_observations``) — при накоплении
        ``_PROCESS_OBS_MAX_PENDING`` имён или по истечении
        ``_PROCESS_OBS_FLUSH_INTERVAL_SEC``. Счётчик ``connections`` и ``last_pid``
        ведутся в памяти: новый pid процесса перезаписывает прежний (контракт §4:
        ``last_pid`` = последний замеченный). Буфер ограничен
        ``_PROCESS_OBS_MAX_NAMES``: имена сверх лимита не копятся (страница
        «Процессы» всё равно лимитирована хранилищем).
        """
        key = _proc_obs_name(name)
        if not key:
            return
        # pid 0/мусор от движка означает «неизвестен» — оставляем прежний last_pid.
        pid_value: int | None = None
        try:
            if pid is not None and not isinstance(pid, bool):
                candidate = int(pid)
                pid_value = candidate if candidate > 0 else None
        except (TypeError, ValueError):
            pid_value = None
        now = time.monotonic()
        with self._proc_obs_lock:
            entry = self._proc_obs_pending.get(key)
            if entry is None:
                if len(self._proc_obs_pending) >= _PROCESS_OBS_MAX_NAMES:
                    return
                entry = {"pid": None, "connections": 0, "last_ts": now}
                self._proc_obs_pending[key] = entry
            entry["connections"] = int(entry.get("connections") or 0) + 1
            if pid_value is not None:
                entry["pid"] = pid_value
            entry["last_ts"] = now
            due = (
                len(self._proc_obs_pending) >= _PROCESS_OBS_MAX_PENDING
                or (now - self._proc_obs_last_flush) >= _PROCESS_OBS_FLUSH_INTERVAL_SEC
            )
        if due:
            self.flush_process_observations()

    def flush_process_observations(self) -> int:
        """Сбросить буфер наблюдений в БД одной пачкой; вернуть число записанных имён.

        Детерминированная точка сброса: её дёргает ``note_process_seen`` по порогу,
        тесты — напрямую (без ожидания таймера). Сбой записи не выходит наружу:
        наблюдение вспомогательное, публикация лога от него не зависит.
        """
        with self._proc_obs_lock:
            pending = self._proc_obs_pending
            self._proc_obs_pending = {}
            self._proc_obs_last_flush = time.monotonic()
        written = 0
        for name, entry in pending.items():
            try:
                row = self.note_process_observation(
                    name,
                    entry.get("pid"),
                    connections_delta=int(entry.get("connections") or 1),
                )
            except Exception as exc:
                log(f"process-policies: наблюдение процесса не записано: {exc}", "DEBUG")
                continue
            if row is not None:
                written += 1
        return written

    def note_process_observation(
        self,
        name: Any,
        pid: Any = None,
        *,
        connections_delta: int = 1,
        seen_at: str | None = None,
    ) -> dict[str, Any] | None:
        """Отметить наблюдение процесса (``name`` с pid ``pid``) — событие из лога.

        Тонкая обёртка над ``storage.upsert_process_observation``: вызывающему
        (поток чтения вывода winws2) не нужен импорт storage и обработка ошибок —
        наблюдение не должно ронять разбор лога, поэтому любые сбои → ``None``.
        ``connections_delta``/``seen_at`` — для пачки из ``flush_process_observations``
        (за одно соединение — один ``connections``).
        """
        try:
            return self._storage().upsert_process_observation(
                name, pid, connections_delta=connections_delta, seen_at=seen_at
            )
        except Exception as exc:
            log(f"process-policies: наблюдение процесса не записано: {exc}", "DEBUG")
            return None

    def process_policies_get(self) -> dict[str, Any]:
        """GET /api/process-policies → ``{enabled, policies}`` (контракт §5)."""
        from orch.core import pid_rules

        return {"enabled": pid_rules.is_enabled(), "policies": pid_rules.get_policies()}

    def process_policies_save(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """PUT /api/process-policies ``{enabled?, policies}`` → ``{ok}`` + применение.

        Валидация строгая (форма значения + диапазон стратегий runtime-конфига):
        ``PidRulesError`` — это ``ValueError``, API отдаёт на него 400 с текстом.
        Применение: запись ``[process_rules.policies]`` в config.toml,
        перегенерация нашего позднего lua-init и рестарт движка, если он запущен
        (незапущенный — просто получает новый конфиг при следующем старте).
        """
        from orch.core import pid_rules

        if payload is not None and not isinstance(payload, dict):
            raise pid_rules.PidRulesError("Тело запроса должно быть объектом {enabled?, policies}")
        body = payload or {}
        if "policies" not in body and "enabled" not in body:
            raise pid_rules.PidRulesError("Пустое обновление: ожидается policies и/или enabled")
        section_payload: dict[str, Any] = {}
        if "enabled" in body:
            section_payload["enabled"] = bool(body.get("enabled"))
        if "policies" in body:
            # Проверяем здесь же, чтобы 400 прилетел до записи файла (максимум
            # стратегий считается по runtime-конфигу; запись — тоже валидирует).
            section_payload["policies"] = pid_rules.validate_policies(
                body.get("policies"), max_strategy=pid_rules.max_strategy_number()
            )
        applied = self._update_config_toml_section("process_rules", section_payload)
        self._recreate_process_resolver()
        restarted = self._apply_process_policies_lua()
        return {
            "ok": True,
            "applied": applied,
            "restarted": restarted,
            "config": self.process_policies_get(),
        }

    def _apply_process_policies_lua(self) -> bool:
        """Перегенерация lua-init с ORCH_PID_RULES + рестарт движка, если он запущен.

        Возвращает True, если движок был перезапущен. Регенерация файла — наша
        (``core/lua_priors``), чтобы политика действовала и без рестарта: движок
        читает ``--lua-init=@<файл>`` только при старте, поэтому живой движок
        получает новый файл через штатный ``engine_restart``.
        """
        try:
            from orch.core import lua_priors

            lua_priors.generate_group_priors_lua(str(lua_priors.default_group_priors_lua_path()))
        except Exception as exc:
            # Конфиг уже записан: политика применится со следующим стартом движка.
            log(f"process-policies: lua-init не перегенерирован: {exc}", "WARNING")
        try:
            running = bool(self.ensure_runner().is_running())
        except Exception as exc:
            # Движок не опрошен (ещё не создан/упал) — рестартовать нечего.
            log(f"process-policies: состояние движка неизвестно, рестарта нет: {exc}", "WARNING")
            return False
        if not running:
            return False
        self.engine_restart()
        return True

    # ==================== каталог стратегий ====================

    def strategy_catalog_list(self) -> dict[str, Any]:
        """GET /api/strategies/catalog → записи каталога + счётчики по источникам."""
        from orch.infra.storage import get_strategy_catalog  # контракт infra (сигнатура донора)

        entries = [dict(entry) for entry in get_strategy_catalog() if isinstance(entry, dict)]
        counts = {name: 0 for name in ("http80", "tcp", "udp", "voice")}
        enabled_total = 0
        for entry in entries:
            catalog_name = str(entry.get("catalog") or "")
            if catalog_name in counts:
                counts[catalog_name] += 1
            if bool(entry.get("enabled")):
                enabled_total += 1
        return {"ok": True, "entries": entries, "counts": counts, "enabled_count": enabled_total}

    def import_strategy_catalog(self) -> dict[str, int]:
        """POST /api/strategies/catalog/import → импорт каталогов winws2 из установки."""
        try:
            from orch.core.strategy_catalog import import_catalog_from_install  # контракт core

            counts = dict(import_catalog_from_install() or {})
        except Exception as exc:
            raise ServiceError(f"Импорт каталога стратегий не удался: {exc}") from exc
        return counts

    def toggle_strategy_catalog_entry(self, catalog: str, key: str, enabled: bool) -> dict[str, Any]:
        """POST /api/strategies/catalog/toggle {catalog, key, enabled} — флаг записи каталога."""
        from orch.infra.storage import get_strategy_catalog, set_strategy_catalog  # контракт infra

        catalog = str(catalog or "").strip()
        key = str(key or "").strip()
        if not catalog or not key:
            raise ServiceError("Не указаны catalog/key записи каталога стратегий")
        entries = [dict(entry) for entry in get_strategy_catalog() if isinstance(entry, dict)]
        target: dict[str, Any] | None = None
        for entry in entries:
            if entry.get("catalog") == catalog and entry.get("key") == key:
                target = entry
                break
        if target is None:
            raise ServiceError("Запись не найдена в каталоге стратегий")
        target["enabled"] = bool(enabled)
        set_strategy_catalog(entries)
        enabled_total = sum(1 for entry in entries if bool(entry.get("enabled")))
        return {
            "catalog": catalog,
            "key": key,
            "enabled": bool(enabled),
            "enabled_total": enabled_total,
        }


# ==================== singleton сервиса ====================

_service: OrchestraService | None = None
_service_lock = threading.Lock()


def get_service() -> OrchestraService:
    """Singleton сервисного слоя: один runner и одна шина на приложение."""
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = OrchestraService()
    return _service
