"""``[direct_first]``: модель, нормализация и lua-эмиссия direct-first по периоду.

Контракт — ``docs/probe-driven-learning.md`` §5, правило 2: «первая попытка за
период для соединений группы — всегда ``pass`` (direct), независимо от
закреплённой стратегии; не пустило — возвращаемся к закреплённой и учимся
дальше». Это обобщение штатного PASS-RETRY движка (``combined-detector.lua``:
только TCP, один раз за запуск движка) на конфиг:

```toml
[direct_first]
groups = ["game"]
period_sec = 600
proto = "tcp,udp"
```

Где живёт:

- чтение/запись значений — секция ``[direct_first]`` config.toml
  (``infra/config.py`` → ``AppConfig.direct_first_*``);
- эмиссия — константы ``ORCH_DF_*`` в нашем позднем lua-init
  (``core/lua_priors.py``, файл ``data/lua/group_priors.lua``), исполнение —
  в движке на каждом desync-вызове;
- здесь только модель, нормализация и сериализация (без FastAPI и без Lua).

Ключевое свойство обратной совместимости: ``groups = []`` (дефолт) — фича
выключена, ``ORCH_DF_ENABLED = false``, хук в lua не ставится вовсе, поведение
движка ровно как раньше.

Почему номер стратегии ``pass`` — 1: в runtime-конфиге движка ``:strategy=1``
и есть поставочная pass-стратегия (пакет не модифицируется) — тот же номер
используют ``core/pid_rules.py`` (политика ``pass``) и PASS-RETRY.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from orch.infra import config as _config
from orch.infra.logger import log

#: Дефолт периода, если ключа нет: 10 минут. Одна direct-попытка на цель за период.
DEFAULT_PERIOD_SEC = 600
#: Допустимые протоколы (порядок фиксирован: он же порядок в lua-константах).
VALID_PROTOS: tuple[str, ...] = ("tcp", "udp")
#: Имя группы игровых серверов (пользовательский список game-servers.ipset).
GAME_GROUP = "game"
#: Номер стратегии pass в runtime-конфиге движка.
PASS_STRATEGY = 1

_GROUPS_SPLIT_RE = re.compile(r"[,\s;]+")


@dataclass(frozen=True, slots=True)
class DirectFirstSpec:
    """Разобранная секция ``[direct_first]`` (нормализованные значения)."""

    groups: tuple[str, ...] = ()
    period_sec: int = DEFAULT_PERIOD_SEC
    protos: tuple[str, ...] = VALID_PROTOS

    @property
    def enabled(self) -> bool:
        """Фича включена, только если перечислена хотя бы одна группа цели."""
        return bool(self.groups)

    def applies_to(self, proto: Any) -> bool:
        """Применяется ли direct-first к протоколу ``proto`` (``tcp``/``udp``)."""
        text = str(proto or "").strip().lower()
        return bool(text) and text in self.protos


def normalize_groups(value: Any) -> tuple[str, ...]:
    """Имена групп -> нормализованный кортеж: нижний регистр, без дублей/пустых.

    Зеркалит разбор ``infra.config._group_names`` (infra не может зависеть от
    core, поэтому нормализация повторена здесь для значений, пришедших не из
    config.toml — например от API/тестов).
    """
    if isinstance(value, str):
        items: list[Any] = _GROUPS_SPLIT_RE.split(value)
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return ()
    groups: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip().lower()
        if not text or text in seen:
            continue
        seen.add(text)
        groups.append(text)
    return tuple(groups)


def normalize_protos(value: Any) -> tuple[str, ...]:
    """Протоколы -> подмножество ``("tcp", "udp")``; пусто/мусор -> оба."""
    if isinstance(value, str):
        items: list[Any] = _GROUPS_SPLIT_RE.split(value)
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = []
    found = {str(item).strip().lower() for item in items}
    protos = tuple(proto for proto in VALID_PROTOS if proto in found)
    return protos or VALID_PROTOS


def normalize_period(value: Any) -> int:
    """Период в секундах: 1..86400; мусор -> ``DEFAULT_PERIOD_SEC``."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PERIOD_SEC
    return max(1, min(number, 86400))


def spec_from_config(cfg: Any = None) -> DirectFirstSpec:
    """``AppConfig`` -> ``DirectFirstSpec`` (терпимо: любая ошибка = фича выключена).

    Секции нет либо ``groups`` пуст — ``enabled = False``: генератор lua отдаёт
    ``ORCH_DF_ENABLED = false`` и хук не ставится.
    """
    try:
        config = cfg if cfg is not None else _config.get_config()
        return DirectFirstSpec(
            groups=normalize_groups(getattr(config, "direct_first_groups", ())),
            period_sec=normalize_period(
                getattr(config, "direct_first_period_sec", DEFAULT_PERIOD_SEC)
            ),
            protos=normalize_protos(getattr(config, "direct_first_proto", VALID_PROTOS)),
        )
    except Exception as exc:  # конфиг недоступен — фича выключена, движок как раньше
        log(f"direct-first: конфиг недоступен ({exc}), фича выключена", "WARNING")
        return DirectFirstSpec()


def is_enabled(cfg: Any = None) -> bool:
    """Включена ли фича (есть хотя бы одна группа) — для сервиса и тестов."""
    return spec_from_config(cfg).enabled


def lua_bool(value: Any) -> str:
    """Python-bool -> lua-литерал ``true``/``false``."""
    return "true" if value else "false"


def _lua_quote(value: str) -> str:
    """Экранирует строку для double-quoted lua-литерала."""
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def render_lua_block(spec: DirectFirstSpec | None = None, *, cfg: Any = None) -> str:
    """Фрагмент lua-init: константы ``ORCH_DF_*`` для хука в ``group_priors.lua``.

    Ключи групп отсортированы, поэтому текст детерминирован (генератор пишет
    файл на каждый старт движка и сравнивает с текущим). Пустой список групп —
    ``ORCH_DF_ENABLED = false``: хук в lua не ставится, поведение движка прежнее.

    Протоколы эмитируются двумя булевыми константами: у desync-вызова
    доступны только ``desync.dis.tcp``/``desync.dis.udp``, поэтому разбор
    строки в lua не нужен.
    """
    resolved = spec if spec is not None else spec_from_config(cfg)
    rows = "".join(
        f"  [{_lua_quote(group)}] = true,\n" for group in sorted(resolved.groups)
    )
    body = rows or "  -- empty\n"
    return (
        "-- [direct_first] (docs/probe-driven-learning.md §5, правило 2):\n"
        "-- первая попытка за период для целей из ORCH_DF_GROUPS — всегда pass\n"
        f"-- (стратегия {PASS_STRATEGY}), дальше — закреплённая/ротация.\n"
        f"ORCH_DF_ENABLED = {lua_bool(resolved.enabled)}\n"
        f"ORCH_DF_PERIOD_SEC = {int(resolved.period_sec)}\n"
        f"ORCH_DF_PROTO_TCP = {lua_bool(resolved.applies_to('tcp'))}\n"
        f"ORCH_DF_PROTO_UDP = {lua_bool(resolved.applies_to('udp'))}\n"
        "ORCH_DF_GROUPS = {\n"
        f"{body}"
        "}\n"
    )


__all__ = [
    "DEFAULT_PERIOD_SEC",
    "DirectFirstSpec",
    "GAME_GROUP",
    "PASS_STRATEGY",
    "VALID_PROTOS",
    "is_enabled",
    "lua_bool",
    "normalize_groups",
    "normalize_period",
    "normalize_protos",
    "render_lua_block",
    "spec_from_config",
]
