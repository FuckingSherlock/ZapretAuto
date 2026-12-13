"""Политика «по процессу, а не по соединению»: модель, валидация и lua-эмиссия.

Контракт — ``docs/process-attribution.md`` §2 (lua-хук), §3 (конфиг), §5 (API).
Ключ — basename exe в нижнем регистре (``chrome.exe``), значение — одно из:

- ``auto``      — штатное обучение (поведение как без правила);
- ``pass``      — поставочная pass-стратегия (стратегия 1: пакет не модифицируется);
- ``strategy:N`` — принудительная стратегия N из runtime-конфига движка.

Где живёт:

- чтение/запись значений — секция ``[process_rules.policies]`` config.toml
  (``infra/config.py`` → ``AppConfig.process_rules_policies``, флаг
  ``[process_rules].enabled`` переиспользуется: он же гасит и фазу 1, и политику);
- эмиссия — таблица ``ORCH_PID_RULES`` + ``ORCH_PID_RULES_ENABLED`` в наш поздний
  lua-init (``core/lua_priors.py``), исполнение — в движке на каждом пакете;
- API — ``service/commands.py`` (GET/PUT ``/api/process-policies``), здесь только
  валидация и сериализация, без FastAPI.

Валидация значения — **на записи** (контракт §3): ``validate_policies(...,
max_strategy=...)`` проверяет и форму, и диапазон ``1..N``. Чтение из
config.toml диапазон не проверяет: пользователь мог уменьшить число стратегий
уже после записи, и молчаливая потеря правила хуже честного ``auto`` в движке
(движок сам деградирует: нет инстанса с таким ``:strategy=N`` → пакет уходит
pass-through).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from orch.core.strategy_numbering import renumber_circular_strategies
from orch.infra import config as _config
from orch.infra import storage
from orch.infra.logger import log

POLICY_AUTO = "auto"
POLICY_PASS = "pass"
POLICY_STRATEGY_PREFIX = "strategy:"
#: Подсказка для сообщений об ошибках (контракт §3).
POLICY_VALUES_HINT = "auto | pass | strategy:<N>"
#: Префикс синтетического hostkey в lua-хуке: ``orchpid_<имя>``.
LUA_HOSTKEY_PREFIX = "orchpid_"
#: Имя lua-функции, которая подменяет hostkey текущего вызова.
LUA_HOSTKEY_FUNC = "orch_pid_hostkey"
#: Предел длины имени процесса (basename exe); длиннее — точно мусор.
MAX_PROCESS_NAME_LEN = 260

_STRATEGY_VALUE_RE = re.compile(r"^strategy\s*:\s*(\d+)$", re.IGNORECASE)
_STRATEGY_TAG_NUM_RE = re.compile(r":strategy=(\d+)")


class PidRulesError(ValueError):
    """Невалидное имя процесса или значение политики.

    Наследуется от ``ValueError``: сервисный слой (``service/api.py``) уже
    превращает ``ValueError`` в 400 с текстом ошибки.
    """


# ─────────────────────────────────────────────────────────────────────────
# Имя процесса и значение политики
# ─────────────────────────────────────────────────────────────────────────


def normalize_process_name(value: Any) -> str:
    """Приводит имя/путь процесса к ключу политики: basename exe в нижнем регистре.

    Принимает и полный путь (``C:\\Program Files\\Google\\Chrome\\chrome.exe``,
    с любыми разделителями), и голое имя. Пустое имя — ``PidRulesError``.
    """
    raw = str(value if value is not None else "").strip().strip('"').strip("'")
    base = raw.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if not base:
        raise PidRulesError(
            f"Пустое имя процесса: ожидается basename exe (например chrome.exe), получено {value!r}"
        )
    if len(base) > MAX_PROCESS_NAME_LEN:
        raise PidRulesError(
            f"Слишком длинное имя процесса ({len(base)} > {MAX_PROCESS_NAME_LEN}): {base[:64]}…"
        )
    return base


def parse_policy(value: Any, *, max_strategy: int | None = None) -> str:
    """Нормализует значение политики; ``PidRulesError`` для мусора.

    ``strategy:N`` дополнительно проверяется по диапазону ``1..max_strategy``,
    если ``max_strategy`` задан (валидация на записи). Без ``max_strategy``
    проверяется только форма — так читается config.toml.
    """
    text = str(value if value is not None else "").strip().lower()
    if not text:
        raise PidRulesError(f"Пустая политика процесса: ожидается {POLICY_VALUES_HINT}")
    if text == POLICY_AUTO:
        return POLICY_AUTO
    if text == POLICY_PASS:
        return POLICY_PASS
    match = _STRATEGY_VALUE_RE.match(text)
    if not match:
        raise PidRulesError(f"Невалидная политика {value!r}: ожидается {POLICY_VALUES_HINT}")
    number = int(match.group(1))
    if number < 1:
        raise PidRulesError(f"Номер стратегии должен быть >= 1, получено {number}")
    if max_strategy is not None and number > max(1, int(max_strategy)):
        raise PidRulesError(
            f"Стратегия {number} вне диапазона runtime-конфига (1..{max(1, int(max_strategy))})"
        )
    return f"{POLICY_STRATEGY_PREFIX}{number}"


def validate_policies(
    policies: Mapping[Any, Any] | Iterable[tuple[Any, Any]] | None,
    *,
    max_strategy: int | None = None,
) -> dict[str, str]:
    """Проверяет и нормализует всю таблицу политик; ``PidRulesError`` на первой ошибке.

    Возвращает новый dict, отсортированный по имени (детерминированная
    lua-эмиссия). Дубли после нормализации (``Chrome.exe`` + ``chrome.exe``)
    — ошибка: непонятно, какая политика главнее.
    """
    if policies is None:
        return {}
    if isinstance(policies, Mapping):
        items: list[tuple[Any, Any]] = list(policies.items())
    elif isinstance(policies, (list, tuple)):
        items = list(policies)  # type: ignore[list-item]
    else:
        raise PidRulesError(
            "[process_rules.policies] должен быть таблицей {имя процесса: политика}, "
            f"получено {type(policies).__name__}"
        )
    result: dict[str, str] = {}
    for raw_name, raw_value in items:
        name = normalize_process_name(raw_name)
        if name in result:
            raise PidRulesError(f"Дубль процесса после нормализации имени: {name}")
        result[name] = parse_policy(raw_value, max_strategy=max_strategy)
    return dict(sorted(result.items()))


# ─────────────────────────────────────────────────────────────────────────
# Диапазон стратегий runtime-конфига
# ─────────────────────────────────────────────────────────────────────────


def max_strategy_number() -> int:
    """Максимальный номер ``:strategy=N`` доступных стратегий (минимум 1).

    Источник истины — конфиг установки ``<zapret_root>/lua/circular-config.txt``
    после пере-нумерации (``strategy_numbering.renumber_circular_strategies``),
    как в ``core/parking.py::_strategy_count``. Если файла нет (синтетическая
    установка в тестах, урезанная поставка) — добираем номера из истории
    обучения ``storage``. Пусто → 1 (exists только pass).
    """
    numbers: set[int] = set()
    try:
        cfg = _config.get_config()
        config_file = Path(str(cfg.zapret_root)) / "lua" / "circular-config.txt"
        if config_file.is_file():
            text = config_file.read_text(encoding="utf-8", errors="replace")
            renumbered = renumber_circular_strategies(text)
            numbers.update(int(match) for match in _STRATEGY_TAG_NUM_RE.findall(renumbered))
    except Exception as exc:  # конфиг/файл/кодировка — не повод падать
        log(f"process-policies: не удалось посчитать стратегии runtime-конфига: {exc}", "DEBUG")
    try:
        history = storage.get_orchestra_history() or {}
        if isinstance(history, dict):
            for strategies in history.values():
                if not isinstance(strategies, dict):
                    continue
                for strategy_key in strategies:
                    try:
                        numbers.add(int(str(strategy_key)))
                    except (TypeError, ValueError):
                        continue
    except Exception as exc:
        log(f"process-policies: история обучения недоступна: {exc}", "DEBUG")
    return max(numbers) if numbers else 1


# ─────────────────────────────────────────────────────────────────────────
# Конфиг [process_rules] / [process_rules.policies]
# ─────────────────────────────────────────────────────────────────────────


def is_enabled(cfg: Any = None) -> bool:
    """Флаг ``[process_rules].enabled`` (он же ORCH_PID_RULES_ENABLED в lua)."""
    try:
        config = cfg if cfg is not None else _config.get_config()
        return bool(getattr(config, "process_rules_enabled", True))
    except Exception as exc:
        log(f"process-policies: конфиг недоступен ({exc}), считаем выключенными", "WARNING")
        return False


def policies_from_config(cfg: Any = None) -> dict[str, str]:
    """Политики из ``AppConfig.process_rules_policies`` (терпимо к мусору в файле).

    Битые записи выкидываются с логом: политика — не повод не запустить движок.
    """
    try:
        config = cfg if cfg is not None else _config.get_config()
    except Exception as exc:
        log(f"process-policies: конфиг недоступен ({exc}), политик нет", "WARNING")
        return {}
    raw = getattr(config, "process_rules_policies", None)
    if not isinstance(raw, dict) or not raw:
        return {}
    result: dict[str, str] = {}
    for raw_name, raw_value in raw.items():
        try:
            name = normalize_process_name(raw_name)
            if name in result:
                raise PidRulesError(f"дубль процесса после нормализации имени: {name}")
            result[name] = parse_policy(raw_value)
        except PidRulesError as exc:
            log(f"process-policies: запись [process_rules.policies].{raw_name!r} пропущена: {exc}", "WARNING")
    return dict(sorted(result.items()))


def get_policies(cfg: Any = None) -> dict[str, str]:
    """Публичное чтение политик (для сервисного слоя и генератора lua)."""
    return policies_from_config(cfg)


def policy_for(name: Any, policies: Mapping[str, str] | None = None) -> str:
    """Политика для имени процесса: из таблицы или ``auto`` по умолчанию."""
    table = get_policies() if policies is None else policies
    try:
        key = normalize_process_name(name)
    except PidRulesError:
        return POLICY_AUTO
    return str(table.get(key) or POLICY_AUTO)


# ─────────────────────────────────────────────────────────────────────────
# lua-эмиссия (проверяется в tests/test_pid_rules.py, вставляется lua_priors)
# ─────────────────────────────────────────────────────────────────────────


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


def lua_enabled_literal(enabled: bool) -> str:
    """lua-литерал флага ``ORCH_PID_RULES_ENABLED``."""
    return "true" if enabled else "false"


def render_lua_rules_block(policies: Mapping[str, str] | None, *, enabled: bool = True) -> str:
    """Фрагмент lua-init: ``ORCH_PID_RULES`` + ``ORCH_PID_RULES_ENABLED`` (контракт §2).

    Ключи отсортированы, поэтому текст детерминирован (генератор пишет файл
    на каждый старт движка и сравнивает с текущим). Пустая таблица — no-op:
    хук в lua ставится только когда есть хотя бы одна запись.
    """
    rows = "".join(
        f"  [{_lua_quote(str(name))}] = {_lua_quote(str(policy))},\n"
        for name, policy in sorted((policies or {}).items())
    )
    body = rows or "  -- empty\n"
    return (
        "ORCH_PID_RULES = {\n"
        f"{body}"
        "}\n"
        "\n"
        f"ORCH_PID_RULES_ENABLED = {lua_enabled_literal(enabled)}\n"
    )


__all__ = [
    "LUA_HOSTKEY_FUNC",
    "LUA_HOSTKEY_PREFIX",
    "MAX_PROCESS_NAME_LEN",
    "POLICY_AUTO",
    "POLICY_PASS",
    "POLICY_STRATEGY_PREFIX",
    "POLICY_VALUES_HINT",
    "PidRulesError",
    "get_policies",
    "is_enabled",
    "lua_enabled_literal",
    "max_strategy_number",
    "normalize_process_name",
    "parse_policy",
    "policies_from_config",
    "policy_for",
    "render_lua_rules_block",
    "validate_policies",
]
