"""Множество целей ``direct_ok`` — для которых direct (без обхода) РАБОТАЕТ.

Секция ``SECTION_DIRECT_OK`` (``"direct_ok"``) нашего хранилища::

    {target: {"askey": str, "ts": epoch, "mode": "direct" | "fallback",
              "reason": str, "hold_until": epoch, "fails": int}}

Поля состояния (docs/direct-fallback.md):

- ``mode="direct"`` — цель изначально не требует обхода: прямая проба жива, ей
  выдаётся preload ``pass`` (strategy 1, см. ``orchestra_runner._generate_learned_lua``);
- ``mode="fallback"`` — обход не сработал (N FAIL подряд), цель сознательно
  оставлена на прямом проходе, **обучение приостановлено** до ``hold_until``;
  ``reason`` — короткая причина для лога/UI («3 FAIL подряд на strategy 12»),
  ``fails`` — сколько фоллбэков подряд накопилось (им удваивается срок).

Записи без ``mode`` (старые базы) читаются как ``"direct"`` — обратная
совместимость без миграции.

Семантика (direct-first, зафиксирована с заказчиком):

- для каждого нового коннекта (host нет ни в locked, ни в direct_ok, ни в
  whitelist/ignored) сервис запускает baseline-пробу; если проба ok — target
  попадает сюда, а в learned-strategies.lua для него генерируется preload
  pass — «оставляем direct до следующего fail»;
- FAIL-вердикт по direct-цели наращивает счётчик в сервисе; на пороге
  ``remove_fails`` (гистерезис — ``service/commands.py::_note_direct_ok_fail``)
  цель снимается с прямого прохода и снова учится: это переучивание, НЕ фоллбэк;
- ``mode="fallback"`` — «обход хуже ничего» (``service/commands.py::
  _note_fallback_streak``): цель ВНЕ direct_ok набирает FAIL подряд без
  единого SUCCESS; тогда она ставится на короткую паузу обучения, preload pass
  остаётся — прямой проход живее сломанного обхода;
- ``hold_until`` истекает → фоллбэк снимается **лениво при чтении** (фонового
  таймера нет): цель уходит из среза, обучение снова получает одну попытку;
- счётчик ``fails`` живёт в служебной секции истории (``FALLBACK_HISTORY_SECTION``)
  и переживает снятие, поэтому повторный фоллбэк удваивает срок
  (``FALLBACK_HOLD_SEC_MAX`` — максимум сутки), чтобы не долбить заведомо мёртвую
  цель;
- ручная проверка из API (``POST /api/probes/check`` mode=baseline) пишет или
  снимает запись синхронно.

Нормализация target как в parking (``core/parking.py::_norm_target``):
lower, strip, rstrip ``.``. Модуль никогда не падает: исключения логируются.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from orch.infra import storage
from orch.infra.logger import log

_lock = threading.RLock()

MODE_DIRECT = "direct"
MODE_FALLBACK = "fallback"

# Срок паузы обучения по умолчанию ([direct_ok] fallback_hold_sec; короткая пауза —
# это восстановление доступности) и жёсткий максимум удвоения срока
# (docs/direct-fallback.md: «максимум сутки»).
FALLBACK_HOLD_SEC_DEFAULT = 1800.0
FALLBACK_HOLD_SEC_MAX = 86400.0

# Служебная секция истории фоллбэков:
# ``{target: {"askey": str, "reason": str, "fails": int, "ts": epoch}}``.
# Живёт отдельно от SECTION_DIRECT_OK, потому что снятый/истёкший фоллбэк из
# среза direct_ok уходит, а счётчик нужен: повторный фоллбэк обязан удвоить срок.
FALLBACK_HISTORY_SECTION = "direct_fallback_history"


def _norm_domain(target: Any) -> str:
    """Нормализация цели как в parking: lower, strip, rstrip '.'."""
    return str(target or "").strip().lower().rstrip(".")


def _norm_askey(value: Any) -> str:
    return str(value or "tls").strip().lower() or "tls"


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _entry(
    askey: Any,
    ts: float,
    mode: str = MODE_DIRECT,
    reason: str = "",
    hold_until: float = 0.0,
    fails: int = 0,
) -> dict[str, Any]:
    """Одна запись среза в канонической форме (все поля всегда есть)."""
    return {
        "askey": _norm_askey(askey),
        "ts": float(ts or 0.0),
        "mode": MODE_FALLBACK if mode == MODE_FALLBACK else MODE_DIRECT,
        "reason": str(reason or ""),
        "hold_until": float(hold_until or 0.0),
        "fails": max(0, _as_int(fails, 0)),
    }


def _normalize_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Каноническая запись из сырой: записи без ``mode`` — ``"direct"`` (совместимость)."""
    mode = str(entry.get("mode") or MODE_DIRECT).strip().lower()
    if mode not in (MODE_DIRECT, MODE_FALLBACK):
        mode = MODE_DIRECT
    return _entry(
        entry.get("askey"),
        _as_float(entry.get("ts"), 0.0),
        mode,
        str(entry.get("reason") or ""),
        _as_float(entry.get("hold_until"), 0.0) if mode == MODE_FALLBACK else 0.0,
        _as_int(entry.get("fails"), 0),
    )


def _read_section_raw() -> dict[str, dict[str, Any]]:
    """Сырой срез секции, нормализованный: {target: <каноническая запись>}."""
    data = storage.get_json_section(storage.SECTION_DIRECT_OK, {})
    if not isinstance(data, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for target, entry in data.items():
        norm = _norm_domain(target)
        if not norm or not isinstance(entry, dict):
            continue
        result[norm] = _normalize_entry(entry)
    return result


def _read_history() -> dict[str, dict[str, Any]]:
    """История фоллбэков: {target: {"askey", "reason", "fails", "ts"}}."""
    data = storage.get_json_section(FALLBACK_HISTORY_SECTION, {})
    if not isinstance(data, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for target, entry in data.items():
        norm = _norm_domain(target)
        if not norm or not isinstance(entry, dict):
            continue
        result[norm] = {
            "askey": _norm_askey(entry.get("askey")),
            "reason": str(entry.get("reason") or ""),
            "fails": max(0, _as_int(entry.get("fails"), 0)),
            "ts": _as_float(entry.get("ts"), 0.0),
        }
    return result


def _remember_history(target: str, entry: dict[str, Any], fails: int | None = None) -> None:
    """Пишет/обновляет историю фоллбэка цели (нужна для удвоения срока)."""
    try:
        history = _read_history()
        history[target] = {
            "askey": _norm_askey(entry.get("askey")),
            "reason": str(entry.get("reason") or ""),
            "fails": max(0, _as_int(entry.get("fails") if fails is None else fails, 0)),
            "ts": _as_float(entry.get("ts"), 0.0) or time.time(),
        }
        storage.set_json_section(FALLBACK_HISTORY_SECTION, history)
    except Exception as exc:
        log(f"direct: история фоллбэка {target} не записалась: {exc}", "DEBUG")


def _forget_history(target: str) -> None:
    """Стирает историю фоллбэка цели (следующий фоллбэк снова начнёт с базового срока)."""
    try:
        history = _read_history()
        if history.pop(target, None) is not None:
            storage.set_json_section(FALLBACK_HISTORY_SECTION, history)
    except Exception as exc:
        log(f"direct: история фоллбэка {target} не стёрлась: {exc}", "DEBUG")


def _lapse_expired(section: dict[str, dict[str, Any]], now: float) -> list[str]:
    """Снимает истёкшие фоллбэки из среза (мутирует ``section``), историю сохраняет."""
    expired = [
        target
        for target, entry in section.items()
        if entry.get("mode") == MODE_FALLBACK
        and _as_float(entry.get("hold_until"), 0.0) <= now
    ]
    for target in expired:
        entry = section.pop(target, None) or {}
        _remember_history(target, entry)
    return expired


def _read_section(*, persist_lapse: bool = True) -> dict[str, dict[str, Any]]:
    """Срез direct_ok с ленивым истечением фоллбэка (фонового таймера нет).

    Вызывается под ``_lock`` из всех публичных функций. Если что-то истекло —
    запись уходит из среза (цель снова учится), но остаётся в истории.
    """
    section = _read_section_raw()
    expired = _lapse_expired(section, time.time())
    if expired and persist_lapse:
        try:
            storage.set_json_section(storage.SECTION_DIRECT_OK, section)
        except Exception as exc:
            log(f"direct: снятие истёкших фоллбэков {expired} не записалось: {exc}", "DEBUG")
    return section


def get_direct_ok() -> dict[str, dict[str, Any]]:
    """Весь срез direct_ok.

    ``{target: {"askey": str, "ts": epoch, "mode": "direct"|"fallback",
    "reason": str, "hold_until": epoch, "fails": int}}`` (нормализованный,
    истёкшие фоллбэки сняты). Прежние поля не тронуты, новые добавлены.
    """
    try:
        with _lock:
            return _read_section()
    except Exception as exc:
        log(f"direct.get_direct_ok не отработал: {exc}", "ERROR")
        return {}


def get_mode(target: Any) -> str | None:
    """Режим цели: ``"fallback"`` (пауза обучения) | ``"direct"`` | ``None`` (нет в direct_ok)."""
    norm = _norm_domain(target)
    if not norm:
        return None
    try:
        with _lock:
            entry = _read_section().get(norm)
            if entry is None:
                return None
            return MODE_FALLBACK if entry.get("mode") == MODE_FALLBACK else MODE_DIRECT
    except Exception as exc:
        log(f"direct.get_mode({norm}) не отработал: {exc}", "ERROR")
        return None


def get_fallback(target: Any) -> dict[str, Any] | None:
    """Активная запись фоллбэка цели (или ``None``): причина, срок, счётчик."""
    norm = _norm_domain(target)
    if not norm:
        return None
    try:
        with _lock:
            entry = _read_section().get(norm)
            if entry is None or entry.get("mode") != MODE_FALLBACK:
                return None
            return dict(entry)
    except Exception as exc:
        log(f"direct.get_fallback({norm}) не отработал: {exc}", "ERROR")
        return None


def list_fallbacks() -> dict[str, dict[str, Any]]:
    """Только цели в активном фоллбэке: ``{target: {"askey", "reason", "hold_until", ...}}``."""
    try:
        with _lock:
            return {
                target: dict(entry)
                for target, entry in _read_section().items()
                if entry.get("mode") == MODE_FALLBACK
            }
    except Exception as exc:
        log(f"direct.list_fallbacks не отработал: {exc}", "ERROR")
        return {}


def has_fallback_history(target: Any) -> bool:
    """True если цель уже когда-то попадала в фоллбэк (счётчик удвоения сохранён)."""
    norm = _norm_domain(target)
    if not norm:
        return False
    try:
        with _lock:
            entry = _read_history().get(norm) or {}
            return max(0, _as_int(entry.get("fails"), 0)) > 0
    except Exception as exc:
        log(f"direct.has_fallback_history({norm}) не отработал: {exc}", "ERROR")
        return False


def set_direct_ok(target: Any, askey: str = "tls") -> bool:
    """Пишет target в direct_ok как обычный direct (baseline-проба ok). True при успехе."""
    norm = _norm_domain(target)
    if not norm:
        return False
    try:
        with _lock:
            section = _read_section()
            section[norm] = _entry(askey, time.time())
            return bool(storage.set_json_section(storage.SECTION_DIRECT_OK, section))
    except Exception as exc:
        log(f"direct.set_direct_ok({norm}) не отработал: {exc}", "ERROR")
        return False


def set_fallback(
    target: Any,
    askey: str = "tls",
    reason: str = "",
    hold_sec: float = FALLBACK_HOLD_SEC_DEFAULT,
) -> bool:
    """Переводит target в ``direct-fallback``: пауза обучения на ``hold_sec``.

    Повторный фоллбэк (у цели уже есть история) удваивает срок: ``hold_sec`` *
    2**(fails-1), но не больше ``FALLBACK_HOLD_SEC_MAX`` (сутки). Счётчик ``fails``
    хранится в служебной истории и переживает снятие, поэтому «снова провал после
    попытки» не залипает на одном и том же шестичасовом цикле.

    True при успешной записи.
    """
    norm = _norm_domain(target)
    if not norm:
        return False
    base = _as_float(hold_sec, FALLBACK_HOLD_SEC_DEFAULT)
    if base <= 0:
        base = FALLBACK_HOLD_SEC_DEFAULT
    try:
        with _lock:
            section = _read_section()
            history = _read_history()
            prev_fails = max(0, _as_int((history.get(norm) or {}).get("fails"), 0))
            fails = prev_fails + 1
            hold = min(base * float(2 ** (fails - 1)), FALLBACK_HOLD_SEC_MAX)
            now = time.time()
            entry = _entry(askey, now, MODE_FALLBACK, str(reason or ""), now + hold, fails)
            section[norm] = entry
            if not storage.set_json_section(storage.SECTION_DIRECT_OK, section):
                return False
            history[norm] = {
                "askey": entry["askey"],
                "reason": entry["reason"],
                "fails": fails,
                "ts": now,
            }
            try:
                storage.set_json_section(FALLBACK_HISTORY_SECTION, history)
            except Exception as exc:
                log(f"direct: история фоллбэка {norm} не записалась: {exc}", "DEBUG")
            return True
    except Exception as exc:
        log(f"direct.set_fallback({norm}) не отработал: {exc}", "ERROR")
        return False


def clear_fallback(target: Any, *, forget: bool = False) -> bool:
    """Снимает активный фоллбэк: цель уходит из direct_ok и снова получает попытку обучения.

    ``forget=True`` дополнительно стирает историю — следующий фоллбэк начнётся
    с базового срока (по умолчанию история сохраняется: удвоение срока).
    True если активный фоллбэк был.
    """
    norm = _norm_domain(target)
    if not norm:
        return False
    try:
        with _lock:
            section = _read_section()
            entry = section.get(norm)
            if entry is None or entry.get("mode") != MODE_FALLBACK:
                return False
            section.pop(norm, None)
            ok = bool(storage.set_json_section(storage.SECTION_DIRECT_OK, section))
            if forget:
                _forget_history(norm)
            return ok
    except Exception as exc:
        log(f"direct.clear_fallback({norm}) не отработал: {exc}", "ERROR")
        return False


def expire_fallbacks() -> list[str]:
    """Ленивая проверка срока: снимает истёкшие фоллбэки, возвращает их цели.

    Фонового таймера нет — состояние снимается при первом чтении (сервис зовёт
    эту функцию, чтобы опубликовать строку ``[DIRECT] ... фоллбэк истёк``).
    """
    try:
        with _lock:
            before = set(_read_section_raw())
            after = set(_read_section())
            return sorted(before - after)
    except Exception as exc:
        log(f"direct.expire_fallbacks не отработал: {exc}", "ERROR")
        return []


def remove_direct_ok(target: Any) -> bool:
    """Удаляет target из direct_ok (FAIL-вердикт / ручная проба fail). True если запись была."""
    norm = _norm_domain(target)
    if not norm:
        return False
    try:
        with _lock:
            section = _read_section()
            if norm not in section:
                return False
            section.pop(norm, None)
            return bool(storage.set_json_section(storage.SECTION_DIRECT_OK, section))
    except Exception as exc:
        log(f"direct.remove_direct_ok({norm}) не отработал: {exc}", "ERROR")
        return False


def is_direct_ok(target: Any) -> bool:
    """True если у target обычный ``mode="direct"`` (прямой проход работает по существу).

    Цель в ``fallback`` здесь False: она осталась в срезе ради preload pass, но
    прямой проход для неё — вынужденный (``get_mode`` вернёт ``"fallback"``).
    """
    norm = _norm_domain(target)
    if not norm:
        return False
    try:
        with _lock:
            entry = _read_section().get(norm)
            return bool(entry) and entry.get("mode") == MODE_DIRECT
    except Exception as exc:
        log(f"direct.is_direct_ok({norm}) не отработал: {exc}", "ERROR")
        return False


__all__ = [
    "FALLBACK_HISTORY_SECTION",
    "FALLBACK_HOLD_SEC_DEFAULT",
    "FALLBACK_HOLD_SEC_MAX",
    "MODE_DIRECT",
    "MODE_FALLBACK",
    "clear_fallback",
    "expire_fallbacks",
    "get_direct_ok",
    "get_fallback",
    "get_mode",
    "has_fallback_history",
    "is_direct_ok",
    "list_fallbacks",
    "remove_direct_ok",
    "set_direct_ok",
    "set_fallback",
]
