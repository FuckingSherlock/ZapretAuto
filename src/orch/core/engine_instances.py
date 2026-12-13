"""Экземпляры движка «general»/«games» (docs/engine-instances.md, фазы 1-3).

Правило номер один дока: наборы портов у двух экземпляров обязаны быть
дизъюнктными — пересекающиеся фильтры WinDivert дают двойной userspace-круг
и перестановку пакетов, для игры это хуже одного экземпляра. Поэтому
дизъюнктность проверяется здесь, при подготовке к запуску, а не «на глаз»:
пересечение = отказ запуска с внятной ошибкой (какой порт заявлен дважды),
никакого молчаливого «ну пусть будет».

Слои:

- ``EngineInstanceSpec`` — нормализованная спека одного экземпляра (из
  ``[engines]`` config.toml через ``specs_from_config``);
- ``effective_instance_specs`` — постоянное деление (решение пользователя):
  фильтр «general» НЕзависим от тумблера и всегда равен «весь трафик минус
  игровые порты» — игровые порты вычитаются из его наборов один раз при
  сборке координатора. Поэтому тумблер «игры» трогает только экземпляр
  «games» (старт/стоп поверх неизменного «general»), никакие рестарты
  «general» при переключении не нужны, а дизъюнктность пары
  «general/games» гарантируется построением, не договорённостью;
- ``validate_instance_specs`` — инварианты дока (непустые наборы, имена,
  80/443 только у «общего», дизъюнктность прочих пар);
- ``EngineInstances`` — координатор lifecycle: N процессов winws2 со
  своими runtime-конфигами и логами, старт/стоп всех или одного,
  авто-рестарт после неожиданного выхода (тот же ключ config.toml
  ``auto_restart_engine_on_exit``, per-instance счётчик попыток).

Фича выключена ([engines] нет / enabled = false) — сервис живёт с одним
движком ровно как раньше: этот модуль просто не используется.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from orch.infra.logger import log

# Имена, за которыми док закрепляет особую семантику.
GENERAL_INSTANCE_NAME = "general"
GAMES_INSTANCE_NAME = "games"

# Порты, которые док запрещает отдавать игровому инстансу: там живёт весь
# остальной мир, игровые 443-хосты идут через hostlist «общего».
_WEB_PORTS = frozenset({80, 443})

# Сколько портов пересечения показывать в сообщении об ошибке целиком.
_MAX_CONFLICT_PORTS_IN_MESSAGE = 8

# Авто-рестарт после неожиданного выхода: не больше N попыток подряд,
# пауза между попытками; счётчик сбрасывается, если инстанс прожил дольше
# этой границы (та же семантика, что у одиночного движка в service).
AUTO_RESTART_MAX_ATTEMPTS = 3
AUTO_RESTART_PAUSE_SEC = 5.0
AUTO_RESTART_LIVED_RESET_SEC = 60.0


class EngineInstancesError(Exception):
    """Отказ запуска: конфигурация экземпляров нарушает инварианты дока."""


@dataclass(frozen=True, slots=True)
class EngineInstanceSpec:
    """Спека одного экземпляра движка (порты — нормализованные токены)."""

    name: str
    enabled: bool = True
    tcp_ports: tuple[str, ...] = ()
    udp_ports: tuple[str, ...] = ()
    capture_inbound: bool = True
    raw_parts: tuple[str, ...] = ()
    learning_enabled: bool = True

    @staticmethod
    def expand_port_tokens(tokens: Iterable[str]) -> frozenset[int]:
        """Токены ``"N"`` / ``"N-M"`` → множество портов (для дизъюнктности).

        Границы клампятся в 1..65535 ровно как в парсере config.toml
        (``infra.config._port_tokens``): рукописная спека (тесты/API) не должна
        давать порт 70000, которого не бывает у фильтра и который не совпал бы
        с тем же портом из конфига.
        """
        ports: set[int] = set()
        for token in tokens or ():
            text = str(token).strip()
            if not text:
                continue
            start, _sep, end = text.partition("-")
            try:
                lo = int(start.strip())
                hi = int(end.strip()) if end.strip() else lo
            except ValueError:
                continue
            lo = max(1, min(lo, 65535))
            hi = max(1, min(hi, 65535))
            if hi < lo:
                lo, hi = hi, lo
            ports.update(range(lo, hi + 1))
        return frozenset(ports)

    @property
    def tcp_port_set(self) -> frozenset[int]:
        return self.expand_port_tokens(self.tcp_ports)

    @property
    def udp_port_set(self) -> frozenset[int]:
        return self.expand_port_tokens(self.udp_ports)


def specs_from_config(cfg: Any) -> tuple[EngineInstanceSpec, ...]:
    """AppConfig ([engines]) → спеки экземпляров.

    Фича выключена → пусто (один движок, как раньше). Сырые строки портов
    уже нормализованы парсером конфига; здесь только перевод в спеки.
    """
    if not bool(getattr(cfg, "engines_enabled", False)):
        return ()
    specs: list[EngineInstanceSpec] = []
    for raw in getattr(cfg, "engine_instances", ()) or ():
        specs.append(
            EngineInstanceSpec(
                name=str(getattr(raw, "name", "") or ""),
                enabled=bool(getattr(raw, "enabled", True)),
                tcp_ports=tuple(getattr(raw, "tcp_ports", ()) or ()),
                udp_ports=tuple(getattr(raw, "udp_ports", ()) or ()),
                capture_inbound=bool(getattr(raw, "capture_inbound", True)),
                raw_parts=tuple(getattr(raw, "raw_parts", ()) or ()),
                learning_enabled=bool(getattr(raw, "learning_enabled", True)),
            )
        )
    return tuple(specs)


def _compress_ports(ports: Iterable[int]) -> tuple[str, ...]:
    """Множество портов → отсортированные токены ``"N"``/``"N-M"`` (минимальные диапазоны).

    Обратная операция к ``expand_port_tokens``: результат вычитания наборов
    возвращается в форму токенов спеки (какие едят ``--wf-tcp-out`` и
    ``tcp_ports`` в статусе/конфиге).
    """
    ordered = sorted({int(port) for port in ports or ()})
    tokens: list[str] = []
    index = 0
    while index < len(ordered):
        start = end = ordered[index]
        index += 1
        while index < len(ordered) and ordered[index] == end + 1:
            end = ordered[index]
            index += 1
        tokens.append(str(start) if start == end else f"{start}-{end}")
    return tuple(tokens)


def subtract_instance_ports(
    base: EngineInstanceSpec, exclusion: EngineInstanceSpec
) -> EngineInstanceSpec:
    """Спека ``base`` минус порты и raw-part'ы ``exclusion`` (по протоколам).

    Имя/флаги/learning/capture_inbound наследуются от ``base``: сужается
    только захват. Используется для постоянного фильтра «general» =
    «весь трафик минус игровые порты» (docs/engine-instances.md).
    """
    tcp = base.tcp_port_set - exclusion.tcp_port_set
    udp = base.udp_port_set - exclusion.udp_port_set
    excluded_parts = {str(part) for part in exclusion.raw_parts or ()}
    return EngineInstanceSpec(
        name=base.name,
        enabled=base.enabled,
        tcp_ports=_compress_ports(tcp),
        udp_ports=_compress_ports(udp),
        capture_inbound=base.capture_inbound,
        raw_parts=tuple(part for part in base.raw_parts or () if str(part) not in excluded_parts),
        learning_enabled=base.learning_enabled,
    )


def effective_instance_specs(specs: Iterable[EngineInstanceSpec]) -> tuple[EngineInstanceSpec, ...]:
    """Спеки под постоянную модель деления (docs/engine-instances.md).

    Если спека «games» есть, «general» сужается: из его наборов портов и
    raw-part'ов вычитаются игровые. Это происходит ВСЕГДА, независимо от
    тумблера «игры»: фильтр «общего» постоянен, тумблер только стартует/гасит
    экземпляр «games» поверх неизменного «general» (игровой трафик при
    выключенном тумблере вообще не захватывается WinDivert — идёт напрямую).

    - «games» в конфиге нет → спеки возвращаются как есть (эксклюзивные
      порты вычитать не из чего);
    - «general» после вычитания пуст → ``EngineInstancesError``: движок,
      который не захватывает ничего, бессмыслен (пересечение наборов в
      конфиге теперь не ошибка, а ровно этот случай — вычитание само
      обеспечивает дизъюнктность пары general/games).
    """
    items = tuple(specs or ())
    games = next((spec for spec in items if spec.name == GAMES_INSTANCE_NAME), None)
    if games is None:
        return items
    narrowed: list[EngineInstanceSpec] = []
    for spec in items:
        if spec.name != GENERAL_INSTANCE_NAME:
            narrowed.append(spec)
            continue
        general = subtract_instance_ports(spec, games)
        if not general.tcp_ports and not general.udp_ports:
            raise EngineInstancesError(
                "[engines]: после вычитания игровых портов экземпляр «general» "
                "не захватывает ни одного порта — его наборы в конфиге целиком "
                f"покрыты наборами «{GAMES_INSTANCE_NAME}»: "
                f"tcp={list(spec.tcp_ports)}, udp={list(spec.udp_ports)}"
            )
        narrowed.append(general)
    return tuple(narrowed)


def _conflict_ports_message(proto: str, ports: Iterable[int], first: str, second: str) -> str:
    listed = sorted(ports)
    shown = [str(port) for port in listed[:_MAX_CONFLICT_PORTS_IN_MESSAGE]]
    if len(listed) > len(shown):
        shown.append(f"… ещё {len(listed) - len(shown)}")
    return f"{proto}-порт {', '.join(shown)} заявлен дважды: экземпляры «{first}» и «{second}»"


def find_port_conflicts(specs: Iterable[EngineInstanceSpec]) -> list[str]:
    """Пересечения портов между всеми парами экземпляров (tcp и udp отдельно).

    Возвращает список сообщений (пустой = дизъюнктно). Входящий поток
    повторяет исходящий набор своего экземпляра, поэтому дизъюнктность по
    исходящим достаточна; raw-part'ы payload-овые и портами не описываются
    (см. docs/engine-instances.md и примечание в config.toml).
    """
    items = [spec for spec in specs or ()]
    messages: list[str] = []
    for index, first in enumerate(items):
        for second in items[index + 1:]:
            for proto, first_set, second_set in (
                ("tcp", first.tcp_port_set, second.tcp_port_set),
                ("udp", first.udp_port_set, second.udp_port_set),
            ):
                intersection = first_set & second_set
                if intersection:
                    messages.append(_conflict_ports_message(proto, intersection, first.name, second.name))
    return messages


def validate_instance_specs(specs: Iterable[EngineInstanceSpec]) -> None:
    """Инварианты docs/engine-instances.md; нарушение — EngineInstancesError.

    Вызывается на EFFECTIVE-спеках (после ``effective_instance_specs``):
    пара «general/games» дизъюнктна по построению, так что проверка ловит
    пересечения прочих пар (кастомные экземпляры) и следующие инварианты:

    - хоть один экземпляр должен существовать;
    - имена уникальны;
    - экземпляр обязан захватывать хоть что-то (пустые tcp И udp = движок,
      который ничего не перехватывает — бессмысленный запуск);
    - 80/443 нельзя отдавать «games»: там живёт весь остальной мир.
    """
    items = tuple(specs or ())
    if not items:
        raise EngineInstancesError(
            "[engines]: не найдено ни одного экземпляра движка — включите [engines].enabled "
            "и опишите [[engines.instances]] (или уберите секцию, чтобы вернуть один движок)"
        )
    seen: set[str] = set()
    for spec in items:
        if spec.name in seen:
            raise EngineInstancesError(f"[engines]: дублирующееся имя экземпляра: «{spec.name}»")
        seen.add(spec.name)
        if not spec.tcp_port_set and not spec.udp_port_set:
            raise EngineInstancesError(
                f"[engines]: экземпляр «{spec.name}» не захватывает ни одного порта "
                "(tcp_ports и udp_ports оба пусты) — заполните наборы портов"
            )
        if spec.name == GAMES_INSTANCE_NAME:
            web_claimed = _WEB_PORTS & (spec.tcp_port_set | spec.udp_port_set)
            if web_claimed:
                raise EngineInstancesError(
                    "[engines]: " + _conflict_ports_message(
                        "tcp/udp", web_claimed, spec.name, GENERAL_INSTANCE_NAME
                    )
                    + " — 80/443 нельзя отдавать игровому инстансу: там живёт весь "
                    "остальной мир, игровые 443-хосты идут через hostlist «общего» "
                    "(docs/engine-instances.md)"
                )
    conflicts = find_port_conflicts(items)
    if conflicts:
        raise EngineInstancesError(
            "[engines]: фильтры WinDivert экземпляров пересекаются — запуск отменён. "
            + "; ".join(conflicts)
        )


class EngineInstances:
    """Координатор N экземпляров движка: раздельные процессы, логи и lifecycle.

    Порядок старта — порядок спек (general раньше games): веб-трафик не должен
    зависеть от того, поднялся ли игровой инстанс. Ошибка одного экземпляра не
    останавливает остальные (частичный подъём честно виден в statusах),
    но любая ошибка = неуспех операции целиком.

    Все операции сериализуются внутренним ``_op_lock``; сервисный слой
    дополнительно держит свой ``_op_lock`` — двойная сериализация безвредна.
    """

    def __init__(
        self,
        specs: Iterable[EngineInstanceSpec],
        runner_factory: Callable[[EngineInstanceSpec], Any] | None = None,
        *,
        auto_restart_enabled_fn: Callable[[], bool] | None = None,
    ) -> None:
        # Постоянное деление (docs/engine-instances.md): фильтр «general»
        # сужается на игровые порты ещё здесь, один раз, — дальше тумблер
        # «игры» только стартует/гасит процесс «games», не пересобирая
        # «general». Валидация идёт по effective-спекам: дизъюнктность
        # пары general/games гарантирована построением, кастомные пары
        # проверяются честно.
        self._specs: tuple[EngineInstanceSpec, ...] = effective_instance_specs(
            tuple(specs or ())
        )
        validate_instance_specs(self._specs)
        self._runner_factory = runner_factory or self._default_runner_factory
        self._auto_restart_enabled_fn = auto_restart_enabled_fn or (lambda: False)
        self._lock = threading.RLock()
        # Сериализация lifecycle-операций и авто-рестартов (как _op_lock сервиса).
        self._op_lock = threading.RLock()
        self._runners: dict[str, Any] = {}
        for spec in self._specs:
            self._runners[spec.name] = self._runner_factory(spec)
        # Пользовательская остановка per-instance: авто-рестарт не поднимает
        # то, что пользователь явно погасил (master-выключатель гасит всех).
        self._user_stopped: set[str] = set()
        # Состояние монитора и счётчики авто-рестарта per-instance.
        self._was_running: dict[str, bool] = {spec.name: False for spec in self._specs}
        self._running_since: dict[str, float] = {}
        self._auto_attempts: dict[str, int] = {}
        self._auto_gave_up: set[str] = set()

    # ── спеки/раннеры ─────────────────────────────────────────────────────

    @staticmethod
    def _default_runner_factory(spec: EngineInstanceSpec) -> Any:
        from orch.core.orchestra_runner import OrchestraRunner

        return OrchestraRunner(instance=spec)

    @property
    def specs(self) -> tuple[EngineInstanceSpec, ...]:
        return self._specs

    @property
    def primary(self) -> Any:
        """Раннер «общего» экземпляра — точка совместимости для legacy-API.

        Все старые ручки (логи, обучение, whitelist) работают с ним, как
        раньше работали с единственным движком.
        """
        runner = self._runners.get(GENERAL_INSTANCE_NAME)
        if runner is not None:
            return runner
        if self._specs:
            return self._runners[self._specs[0].name]
        raise EngineInstancesError("[engines]: нет ни одного экземпляра движка")

    def spec(self, name: str) -> EngineInstanceSpec:
        normalized = str(name or "").strip().lower()
        for spec in self._specs:
            if spec.name == normalized:
                return spec
        raise ValueError(f"Неизвестный экземпляр движка: {name!r}")

    def get_runner(self, name: str) -> Any:
        return self._runners[self.spec(name).name]

    @property
    def any_running(self) -> bool:
        with self._lock:
            return any(self._runner_is_running(runner) for runner in self._runners.values())

    @staticmethod
    def _runner_is_running(runner: Any) -> bool:
        try:
            return bool(runner.is_running())
        except Exception:
            return False

    # ── lifecycle ─────────────────────────────────────────────────────────

    def _start_one(self, spec: EngineInstanceSpec, *, reset_auto: bool = True) -> None:
        """Запуск одного экземпляра; ошибка — EngineInstancesError с причиной.

        Дизъюнктность перепроверяется на каждом старте: конфиг читается
        один раз при сборке, но отказ обязан происходить именно в момент
        генерации runtime-конфигов/запуска, а не молча «как-нибудь потом».

        ``reset_auto`` сбрасывает счётчик авто-рестартов и запрет повторных
        попыток. Это делает ТОЛЬКО пользовательский старт (мастер-выключатель
        или per-instance): авто-рестарт обязан идти с reset_auto=False, иначе
        экземпляр, который стартует и сразу умирает (crash-loop), перезапускался
        бы бесконечно — ``AUTO_RESTART_MAX_ATTEMPTS`` ограничивал бы лишь
        неудачные старты, а не рестарты. Счётчик в авто-пути сбрасывается
        только «lived-сбросом» в observe() (движок прожил дольше
        ``AUTO_RESTART_LIVED_RESET_SEC``) — как у одиночного движка в сервисе.
        """
        validate_instance_specs(self._specs)
        runner = self._runners[spec.name]
        try:
            started = bool(runner.start())
        except Exception as exc:  # never-throw: старт падает ошибкой, не исключением наружу
            raise EngineInstancesError(
                f"экземпляр «{spec.name}» не запустился: {type(exc).__name__}: {exc}"
            ) from None
        if not started:
            message = str(getattr(runner, "last_start_error", "") or "").strip()
            raise EngineInstancesError(
                f"экземпляр «{spec.name}» не запустился: {message or 'движок не подтвердил запуск'}"
            )
        self._user_stopped.discard(spec.name)
        if reset_auto:
            self._auto_attempts[spec.name] = 0
            self._auto_gave_up.discard(spec.name)

    def start_all(self) -> None:
        """Мастер-включатель: стартует все ВКЛЮЧЁННЫЕ экземпляры по порядку.

        Ошибка одного не откатывает уже поднятые (веб не должен падать из-за
        игрового инстанса), но поднимается наружу: частичный подъём = ошибка.
        """
        with self._op_lock:
            errors: list[str] = []
            for spec in self._specs:
                if not spec.enabled:
                    continue
                runner = self._runners[spec.name]
                if self._runner_is_running(runner):
                    continue
                try:
                    self._start_one(spec)
                except EngineInstancesError as exc:
                    log(f"[engines] {exc}", "ERROR")
                    errors.append(str(exc))
            if errors:
                raise EngineInstancesError("; ".join(errors))

    def stop_all(self) -> None:
        """Мастер-выключатель: корректный стоп ВСЕХ экземпляров (и выключенных)."""
        with self._op_lock:
            errors: list[str] = []
            for spec in self._specs:
                try:
                    self._stop_one(spec)
                except EngineInstancesError as exc:
                    log(f"[engines] {exc}", "ERROR")
                    errors.append(str(exc))
            if errors:
                raise EngineInstancesError("; ".join(errors))

    def _stop_one(self, spec: EngineInstanceSpec) -> None:
        runner = self._runners[spec.name]
        if not self._runner_is_running(runner):
            self._user_stopped.add(spec.name)
            return
        try:
            stopped = bool(runner.stop())
        except Exception as exc:  # never-throw: остановка падает ошибкой, не исключением
            raise EngineInstancesError(
                f"экземпляр «{spec.name}» не остановился: {type(exc).__name__}: {exc}"
            ) from None
        if not stopped:
            pid = None
            try:
                pid = runner.get_pid()
            except Exception:
                pass
            raise EngineInstancesError(
                f"экземпляр «{spec.name}» не завершился за таймаут (PID: {pid})"
            )
        self._user_stopped.add(spec.name)
        self._auto_attempts[spec.name] = 0

    def start_instance(self, name: str) -> None:
        """Per-instance старт (работает и для выключенного в конфиге)."""
        spec = self.spec(name)
        with self._op_lock:
            self._start_one(spec)

    def stop_instance(self, name: str) -> None:
        spec = self.spec(name)
        with self._op_lock:
            self._stop_one(spec)

    def restart_instance(self, name: str) -> None:
        """Рестарт ТОЛЬКО своего экземпляра: правка игрового не рвёт веб."""
        spec = self.spec(name)
        with self._op_lock:
            self._stop_one(spec)
            self._start_one(spec)

    # ── статус ────────────────────────────────────────────────────────────

    def instance_status(self, name: str, *, enabled: bool | None = None) -> dict[str, Any]:
        """Статус одного экземпляра: name/enabled/running/pid/log_id/last_error + наборы.

        ``enabled`` — эффективный флаг «участвует в мастер-старте», если он
        известен вызывающему: сервис держит пользовательский тумблер (он же
        пишется в config.toml) в памяти, и перезаписывать поле вторым смыслом
        («флаг спеки») незачем — значение вычисляется один раз, здесь. Без
        аргумента отдаётся флаг спеки: модуль остаётся самостоятельным и не
        знает о runtime-тумблерах.
        """
        spec = self.spec(name)
        runner = self._runners[spec.name]
        running = self._runner_is_running(runner)
        pid = None
        if running:
            try:
                pid = runner.get_pid()
            except Exception:
                pid = None
        return {
            "name": spec.name,
            "enabled": bool(spec.enabled) if enabled is None else bool(enabled),
            "running": running,
            "pid": int(pid) if pid is not None else None,
            "log_id": getattr(runner, "current_log_id", None),
            "last_error": (getattr(runner, "last_start_error", "") or None),
            "tcp_ports": ",".join(spec.tcp_ports),
            "udp_ports": ",".join(spec.udp_ports),
            "capture_inbound": bool(spec.capture_inbound),
        }

    def statuses(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {spec.name: self.instance_status(spec.name) for spec in self._specs}

    # ── монитор: неожиданный выход и авто-рестарт per-instance ─────────────

    def observe(self) -> None:
        """Тик монитора сервиса: смерть инстанса вне stop + авто-рестарт.

        Неожиданным считается выход без пользовательской остановки
        (per-instance флаг). Авто-рестарт — только при включённом ключе
        ``auto_restart_engine_on_exit`` (читается живьём), не больше
        ``AUTO_RESTART_MAX_ATTEMPTS`` подряд; счётчик сбрасывается, если
        инстанс прожил дольше ``AUTO_RESTART_LIVED_RESET_SEC``.
        """
        dead: list[EngineInstanceSpec] = []
        with self._lock:
            for spec in self._specs:
                runner = self._runners[spec.name]
                running = self._runner_is_running(runner)
                was_running = self._was_running.get(spec.name, False)
                self._was_running[spec.name] = running
                now = time.monotonic()
                if running:
                    if spec.name not in self._running_since:
                        self._running_since[spec.name] = now
                    continue
                lived: float | None = None
                since = self._running_since.pop(spec.name, None)
                if since is not None:
                    lived = now - since
                if not was_running or spec.name in self._user_stopped:
                    continue
                if lived is not None and lived > AUTO_RESTART_LIVED_RESET_SEC:
                    self._auto_attempts[spec.name] = 0
                    self._auto_gave_up.discard(spec.name)
                dead.append(spec)
        for spec in dead:
            log(
                f"[engines] экземпляр «{spec.name}» завершился вне stop — "
                "наблюдаем авто-рестарт",
                "WARNING",
            )
            threading.Thread(
                target=self._auto_restart_worker,
                args=(spec,),
                name=f"orch-engines-auto-restart-{spec.name}",
                daemon=True,
            ).start()

    def _auto_restart_worker(self, spec: EngineInstanceSpec) -> None:
        while True:
            if spec.name in self._user_stopped or spec.name in self._auto_gave_up:
                return
            attempts = self._auto_attempts.get(spec.name, 0)
            if attempts >= AUTO_RESTART_MAX_ATTEMPTS:
                self._auto_gave_up.add(spec.name)
                log(
                    f"[engines] авто-рестарт «{spec.name}»: {AUTO_RESTART_MAX_ATTEMPTS} "
                    "попытки подряд не подняли экземпляр — прекращаем, нужен ручной запуск",
                    "ERROR",
                )
                return
            if attempts > 0:
                time.sleep(AUTO_RESTART_PAUSE_SEC)
            if spec.name in self._user_stopped or spec.name in self._auto_gave_up:
                return
            try:
                if not self._auto_restart_enabled_fn():
                    return
            except Exception:
                return
            with self._op_lock:
                if spec.name in self._user_stopped:
                    return
                runner = self._runners[spec.name]
                if self._runner_is_running(runner):
                    return  # кто-то успел поднять (пользователь/прошлая попытка)
                self._auto_attempts[spec.name] = self._auto_attempts.get(spec.name, 0) + 1
                attempt = self._auto_attempts[spec.name]
                try:
                    # reset_auto=False: счётчик попыток копит и УСПЕШНЫЕ
                    # авто-рестарты — иначе crash-loop (старт ок, смерть сразу)
                    # перезапускался бы бесконечно.
                    self._start_one(spec, reset_auto=False)
                except EngineInstancesError as exc:
                    log(
                        f"[engines] авто-рестарт «{spec.name}» ({attempt}/"
                        f"{AUTO_RESTART_MAX_ATTEMPTS}) не удался: {exc}",
                        "WARNING",
                    )
                    continue
                log(
                    f"[engines] авто-рестарт «{spec.name}»: экземпляр поднят "
                    f"(попытка {attempt}/{AUTO_RESTART_MAX_ATTEMPTS})",
                    "INFO",
                )
                return


__all__ = [
    "AUTO_RESTART_MAX_ATTEMPTS",
    "EngineInstances",
    "EngineInstancesError",
    "EngineInstanceSpec",
    "GENERAL_INSTANCE_NAME",
    "GAMES_INSTANCE_NAME",
    "effective_instance_specs",
    "find_port_conflicts",
    "specs_from_config",
    "subtract_instance_ports",
    "validate_instance_specs",
]
