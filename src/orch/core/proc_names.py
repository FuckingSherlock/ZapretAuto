"""Резолв pid → имя процесса-инициатора для строк лога движка.

Контракт: ``docs/process-attribution.md`` (§1 п.4 — хвост `` pid=<N>`` в строке
``dpi desync``, §4 — резолв имени на стороне приложения). Патченный winws2
дописывает в строку соединения pid, приложение показывает, ЧЬЁ это соединение;
на поставочном движке хвоста нет — вызывающий получает ``None``, и ничего не
ломается.

Почему Toolhelp32, а не ``psutil``: ``psutil``-скан на целевой машине падает с
``WinError 87`` (``docs/process-attribution.md`` §0, §4), поэтому снимок берём
через уже проверенные привязки ``orch.infra.winapi`` (``enumerate_processes`` =
CreateToolhelp32Snapshot + Process32First/Next).

Кэш — **кэш снимка**, а не кэш pid → имя: один Toolhelp32-снимок (≈10 мс) на окно
``CACHE_TTL_SEC``, общий для всех pid. Строк ``dpi desync`` в логе много (по одной
на соединение) и pid'ов в них тоже много, поэтому кэш «на pid» делал бы снимок на
каждый новый pid — то есть на каждое новое соединение. Здесь снимок берётся не
чаще раза в TTL независимо от числа pid'ов, а ``resolve(pid)`` — это ``dict.get``.
«Имени нет» (процесс уже завершился, pid неизвестен) в пределах окна TTL повторного
снимка не вызывает.

Кэш потокобезопасен: читатель лога движка и HTTP-пул сервиса живут в разных
потоках. Снимок берётся ВНЕ lock: WinAPI-вызов не должен держать остальных
резолверов.

Гарантии публичного API (``resolve`` / ``name_for_pid``): никогда не бросают
исключений; ``None`` — для не-Windows, pid ≤ 0, ошибки WinAPI и неизвестного pid
(процесс уже завершился).
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from orch.infra import winapi

# TTL снимка процессов, сек (контракт: ~2 c).
CACHE_TTL_SEC = 2.0

_lock = threading.Lock()
# Кэш снимка: pid → basename exe в нижнем регистре. None — снимка ещё не было.
_snapshot: Optional[dict[int, str]] = None
# Монотонный момент (``_now``) последнего успешного снимка.
_snapshot_at: float = 0.0


def _now() -> float:
    """Монотонное время в секундах (единственная точка подмены в тестах)."""
    return time.monotonic()


def _winapi_available() -> bool:
    """True, если привязки WinAPI загружены (на не-Windows модуль холостой)."""
    return bool(winapi.is_available())


def _exe_basename(exe: str) -> Optional[str]:
    """basename exe в нижнем регистре: ``C:\\Apps\\Chrome.EXE`` → ``chrome.exe``."""
    text = str(exe or "").strip()
    if not text:
        return None
    # sys.argv/enumerate_processes дают и имя, и полный путь — режем оба вида
    # разделителей, чтобы не зависеть от платформы теста.
    base = text.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return base.lower() or None


def _snapshot_names() -> dict[int, str]:
    """Снимок процессов Toolhelp32: pid → basename exe в нижнем регистре."""
    names: dict[int, str] = {}
    for pid, _parent_pid, exe in winapi.enumerate_processes():
        name = _exe_basename(exe)
        if pid and name:
            names[int(pid)] = name
    return names


def _normalize_snapshot(raw: object) -> dict[int, str]:
    """Приводит снимок к ``dict[int, str]``: мусорные pid/имена отбрасываются."""
    names: dict[int, str] = {}
    if not isinstance(raw, dict):
        return names
    for key, value in raw.items():
        try:
            pid = int(key)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        name = _exe_basename(value) if isinstance(value, str) else str(value or "")
        if name:
            names[pid] = name
    return names


def _cached_snapshot() -> Optional[dict[int, str]]:
    """Снимок pid → имя, не чаще одного раза в ``CACHE_TTL_SEC``.

    Возвращает актуальный снимок окна TTL; ``None`` — снимок не удался (ошибка
    WinAPI не кэшируется: следующий вызов попробует снова, как и раньше).
    """
    global _snapshot, _snapshot_at

    now = _now()
    with _lock:
        cached = _snapshot
        cached_at = _snapshot_at
    if cached is not None and (now - cached_at) < CACHE_TTL_SEC:
        return cached

    # Снимок — вне lock: WinAPI-вызов не должен блокировать остальных читателей.
    try:
        raw = _snapshot_names()
    except Exception:
        # Снимок падает на гонке (процесс умер, нет доступа, драйвер): для
        # атрибуции лога это «имени нет», а не ошибка чтения лога.
        return None
    fresh = _normalize_snapshot(raw)
    taken_at = _now()
    with _lock:
        _snapshot = fresh
        _snapshot_at = taken_at
    return fresh


def _as_pid(pid: object) -> Optional[int]:
    """Приводит pid к положительному ``int``; 0/None/мусор → ``None`` (§1 п.4)."""
    if pid is None or isinstance(pid, bool):
        return None
    try:
        value = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def resolve(pid: Optional[int]) -> Optional[str]:
    """Имя процесса по pid: basename exe в нижнем регистре или ``None``.

    ``None`` — pid неизвестен (0, мусор), процесс уже завершился, снимок не
    удался или мы не на Windows. Исключений не бросает никогда.
    """
    value = _as_pid(pid)
    if value is None or not _winapi_available():
        return None
    snapshot = _cached_snapshot()
    if not snapshot:
        return None
    return snapshot.get(value)


# Второе имя той же функции: контракт движка (§1 п.3) зовёт резолв
# ``orch_proc_name``, парсер лога — ``resolve``. Реализация ровно одна.
name_for_pid = resolve


def reset_cache() -> None:
    """Сбрасывает кэш снимка (тесты и повторная инициализация состояния)."""
    global _snapshot, _snapshot_at
    with _lock:
        _snapshot = None
        _snapshot_at = 0.0
